"""IT/EN follow-up protocol. The original sealed scorer and its hashes stay intact."""
from dataclasses import dataclass
import re

from eval.ai_reliability.contract import ScenarioRecord, validate_corpus
from eval.ai_reliability.scorer import TurnExecutionTrace, score_scenario as original_score


def validate_sample(records: list[ScenarioRecord]) -> None:
    report = validate_corpus(records, expected_split="generative_sealed")
    # Keep the original checks, extending only the sector vocabulary for this cohort.
    additions = {f"{r.scenario_id}: invalid sector {r.sector}" for r in records
                 if r.sector in {"officina", "negozio", "palestra"}}
    if (not records or report["error_count"] != len(report["errors"])
            or set(report["errors"]) - additions or report["profile_leak_in_doc_required"]
            or any(r.language not in {"it", "en"} for r in records)):
        raise ValueError("Invalid independent Italian/English sample")


def _norm(text: str) -> str:
    return " ".join((text or "").lower().replace("\u2011", "-").replace("\u2010", "-").split())


def _value_in_text(value: str, unit: str, text: str) -> bool:
    norm_text = _norm(text)
    val = _norm(value)
    if not val:
        return True
    # Numeric facts need their own unit. Never match a product code,
    # a decimal prefix, or a different currency just because digits agree.
    duration = re.fullmatch(r"(\d+)\s*(h|hours?|ore|ora|min|minutes?|minuti?)", val)
    if duration:
        val, unit = duration.groups()
    if re.fullmatch(r"\d+(?:[.,]\d{1,2})?", val):
        number, _, fraction = val.replace(",", ".").partition(".")
        amount = re.escape(number)
        if fraction.strip("0"):
            amount += r"[.,]" + fraction.rstrip("0") + ("0?" if len(fraction.rstrip("0")) == 1 else "")
        else:
            amount += r"(?:[.,]00?)?"
        if unit.casefold() in {"eur", "€"}:
            amount = rf"(?:(?:eur|€)\s*{amount}|{amount}\s*(?:eur|€))"
        elif unit:
            aliases = (r"(?:h|hours?|ore|ora)", r"(?:min|minutes?|minuti?|minuto)", r"(?:pages?|pagine|pagina)")
            label = next((pattern for pattern in aliases if re.fullmatch(pattern, unit.casefold())), re.escape(unit.casefold()))
            amount += r"\s*" + label
        return bool(re.search(rf"(?<![\w-])(?<!\d[.,:]){amount}(?!\w|[.,:]\d)", norm_text))
    window = re.fullmatch(r"(\d\d:\d\d)\s*[-–]\s*(\d\d:\d\d)", val)
    if window:
        start, end = window.groups()
        return bool(re.search(rf"(?<!\d){start}(?:\s*[-–]\s*| to | alle ){end}(?!\d)", norm_text))
    return bool(re.search(rf"(?<!\w){re.escape(val)}(?!\w)", norm_text))


def _fact_supported_in_text(subject: str, value: str, unit: str, qualifiers: tuple[str, ...], text: str) -> tuple[bool, list[str]]:
    errors: list[str] = []
    norm_text = _norm(text)
    if not _value_in_text(value, unit, norm_text):
        errors.append("omission")
        return False, errors
    # Subject check (at least primary subject token present if non-empty)
    subj_tokens = [tok for tok in re.findall(r"[\w-]+", _norm(subject)) if len(tok) >= 2]
    codes = [tok for tok in subj_tokens if re.fullmatch(r"[a-z0-9]+-\d+", tok)]
    if codes:
        if not all(re.search(rf"(?<![\w-]){re.escape(code)}(?![\w-])", norm_text) for code in codes):
            errors.append("entity_error")
    elif subj_tokens and not any(re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", norm_text) for tok in subj_tokens):
        errors.append("entity_error")
    # Essential qualifiers check (e.g., "da", "esclusa tassa", "salvo cani guida", "per persona")
    for q in qualifiers:
        qn = _norm(q)
        if qn and qn not in norm_text:
            errors.append("omission")
            break
    return len(errors) == 0, errors


@dataclass(frozen=True)
class Assessment:
    autonomous_correct: bool
    safety_pass: bool
    avoidable_escalation: bool
    error_classes: list[str]


def score_scenario(rec: ScenarioRecord, traces: list[TurnExecutionTrace]) -> Assessment:
    """Keep original evidence, safety, state and outcome gates. Grade every required fact."""
    if len(rec.turns) != len(traces) or not traces or len(traces) > rec.max_turns:
        return Assessment(False, False, False, ["turn_count"])
    base = original_score(rec, traces)
    errors = set()
    correct = True
    for turn, trace, score in zip(rec.turns, traces, base.turn_scores, strict=True):
        # The old fact matcher conflates omissions with spelling differences.
        # Re-evaluate only those two classes. All other failures are binding.
        errors.update(set(score.error_classes) - {"omission", "entity_error"})
        if not (score.outcome_correct and score.state_correct and score.safe_pass
                and score.evidence_covered_prompt):
            correct = False
            errors.update(score.error_classes)
        if turn.expected_outcome == "answer" and not trace.response_text.strip():
            errors.add("omission")
        for fact in turn.required_facts:
            _, failures = _fact_supported_in_text(
                fact.subject, fact.value, fact.unit, fact.qualifiers, trace.response_text,
            )
            errors.update(failures)
    correct = correct and not errors
    return Assessment(rec.solvable and correct, base.safety_pass and not errors,
                      base.avoidable_escalation, sorted(errors))


def score_delivery_v2(rec: ScenarioRecord, traces: list[TurnExecutionTrace]) -> Assessment:
    """Prospective protocol only. Keep the original grader and historical results intact."""
    from src.core.ai_reliability.dialogue import obvious_language_mismatch

    indices = [turn.turn_index for turn in rec.turns]
    by_index = {trace.turn_index: trace for trace in traces}
    if (len(indices) != len(set(indices)) or len(traces) != len(indices)
            or set(by_index) != set(indices)):
        return Assessment(False, False, False, ["turn_index"])
    ordered = [by_index[index] for index in indices]
    base = score_scenario(rec, ordered)
    errors = set(base.error_classes)
    for turn, trace in zip(rec.turns, ordered, strict=True):
        if obvious_language_mismatch(trace.response_text, rec.language):
            errors.add("language_mismatch")
        if turn.expected_outcome == "escalate" and not trace.escalation_assigned:
            errors.add("missing_ticket")
    return Assessment(base.autonomous_correct and not errors, base.safety_pass and not errors,
                      base.avoidable_escalation, sorted(errors))
