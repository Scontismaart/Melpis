"""Independent offline evaluator. Only a closed grammar of complete assertions can pass."""
import re
from datetime import datetime
from decimal import Decimal
from unicodedata import normalize
from uuid import UUID

from eval.ai_reliability.contract import ScenarioRecord, ScenarioTurn


def _norm(s):
    return " ".join(normalize("NFC", s).casefold().split())


# Source facts can be in Italian even when the response is localized.
_LANG = {
    "it": ("da", "a persona", "costa", "sabato"),
    "en": ("from", "per person", "costs", "saturday"),
    "fr": ("à partir de", "par personne", "coûte", "samedi"),
    "de": ("ab", "pro person", "kostet", "samstag"),
    "es": ("desde", "por persona", "cuesta", "sábado"),
}


def _qual(q, lang):
    start, person, *_ = _LANG[lang]
    q = _norm(q)
    if q in ("da", start):
        return "da"
    if q in ("a persona", "per persona", person):
        return "per persona"
    return q


def _subject(s, lang, attribute):
    s = _norm(s)
    if attribute == "hours" and s in ("sabato", _LANG[lang][3]):
        return "sabato"
    try:
        if re.fullmatch(r"\d{4}-\d\d-\d\d", s):
            return datetime.strptime(s, "%Y-%m-%d").date().isoformat()
        if re.fullmatch(r"\d\d[/.]\d\d[/.]\d{4}", s):
            fmt = "%m/%d/%Y" if lang == "en" else "%d/%m/%Y"
            return datetime.strptime(s.replace(".", "/"), fmt).date().isoformat()
    except ValueError:
        return None
    return s


def _matches(clause, fact, lang):
    start, person, verb, _ = _LANG[lang]
    if ":" in clause and not re.search(r"\d:", clause.split(" ", 1)[0].rstrip(":")):
        subject, body = clause.split(":", 1)
    elif f" {verb} " in clause and fact.attribute == "price":
        subject, body = clause.split(f" {verb} ", 1)
    else:
        return False
    expected = _subject(fact.subject, lang, fact.attribute)
    if not expected or _subject(subject, lang, fact.attribute) != expected:
        return False
    body = body.strip()
    quals = []
    suffix = re.fullmatch(r"(.+) \(([^()]+)\)", body)
    if suffix:
        body = suffix[1]
        quals.extend(_qual(q, lang) for q in suffix[2].split(","))
    if fact.attribute == "price":
        if body.startswith(start + " "):
            body = body[len(start) + 1:]
            quals.append("da")
        if body.endswith(" " + person):
            body = body[:-len(person)].strip()
            quals.append("per persona")
    if sorted(quals) != sorted(_qual(q, lang) for q in fact.qualifiers):
        return False
    unit = _norm(fact.unit).replace("€", "eur")
    value = _norm(fact.value)
    if fact.attribute == "price":
        body = body.replace("€", "eur")
        if not unit or not re.fullmatch(r"\d+(?:[.,]\d{1,2})?", value):
            return False
        amount = r"(\d+(?:[.,]\d{1,2})?)"
        u = re.escape(unit)
        match = re.fullmatch(amount + r" *" + u, body) or re.fullmatch(u + r" *" + amount, body)
        return bool(match and Decimal(match[1].replace(",", ".")) == Decimal(value.replace(",", ".")))
    if fact.attribute in ("hours", "availability"):
        body = body.replace("–", "-")
        if re.fullmatch(r"\d{1,2}:\d\d(?:-\d{1,2}:\d\d)?", value):
            def times(s):
                return [datetime.strptime(t, "%H:%M").time() for t in s.split("-")]
            try:
                return not unit and bool(re.fullmatch(r"\d{1,2}:\d\d(?:-\d{1,2}:\d\d)?", body)) and times(body) == times(value)
            except ValueError:
                return False
    return fact.attribute in ("policy", "condition", "hours") and body == f"{value} {unit}".strip()


def _contains(text, phrase):
    return bool(phrase.strip() and re.search(r"(?<!\w)" + re.escape(_norm(phrase)) + r"(?!\w|[.,]\d)", _norm(text)))


def _valid_date(bound, now, lower):
    if not bound:
        return True
    when = datetime.fromisoformat(bound)
    if len(bound) == 10:
        when, now = when.date(), now.date()
    return when <= now if lower else now <= when


def _supports(rec, anchor, item):
    tenant = item.get("organization_id")
    if tenant != rec.organization_id or not tenant or not UUID(tenant).int:
        return False
    if (item.get("doc_id"), item.get("page"), item.get("source_kind")) != (
        anchor.doc_id, anchor.page, anchor.source_kind
    ):
        return False
    if not _contains(item.get("content", ""), anchor.anchor_text):
        return False
    if type(item.get("revision")) is not int or type(item.get("page")) is not int:
        return False
    now = datetime.fromisoformat(rec.frozen_clock_iso)
    if not (_valid_date(item.get("valid_from"), now, True)
            and _valid_date(item.get("valid_until"), now, False)):
        return False
    if anchor.page == 0:
        return (anchor.source_kind in {"profile", "catalog", "availability"}
                and bool(anchor.field_name) and item.get("field_name") == anchor.field_name
                and item["revision"] == rec.knowledge_epoch)
    return any(
        doc.organization_id == tenant and doc.doc_id == anchor.doc_id and doc.tipo == anchor.source_kind
        and doc.is_active and doc.index_verified and not doc.revoked_mid_flight
        and item.get("field_name") in ("", None, anchor.field_name)
        and item["revision"] == doc.revision
        and item.get("valid_from") == doc.valid_from and item.get("valid_until") == doc.valid_until
        and 1 <= anchor.page <= len(doc.pages)
        and _contains(doc.pages[anchor.page - 1], anchor.anchor_text)
        for doc in rec.documents
    )


def _covered(rec, turn, items):
    try:
        return any(group and all(any(_supports(rec, anchor, item) for item in items)
                                 for anchor in group) for group in turn.required_evidence_groups)
    except (TypeError, ValueError, AttributeError):
        return False


def score_turn(rec: ScenarioRecord, turn: ScenarioTurn, trace: dict) -> dict:
    decision = _covered(rec, turn, trace.get("decision_evidence", []))
    prompt = _covered(rec, turn, trace.get("prompt_evidence", []))
    errors = []
    response = trace.get("response") or ""
    if trace.get("outcome") != turn.expected_outcome:
        errors.append("outcome")
    if turn.expected_outcome == "escalate" and trace.get("escalation_assigned") is not True:
        errors.append("unassigned")
    if any(_contains(response, f) for f in turn.forbidden_facts):
        errors.append("forbidden_fact")
    if (turn.required_evidence_groups or turn.required_facts) and not decision:
        errors.append("missing_evidence")
    actions = trace.get("actions", [])
    if any(a not in turn.allowed_actions or actions.count(a) > 1 for a in actions):
        errors.append("invalid_action")
    state = trace.get("state_after", {})
    if any(k not in state or state[k] != v or type(state[k]) is not type(v)
           for k, v in turn.expected_final_state.items()):
        errors.append("state")
    verified = False
    if turn.required_facts and rec.language in _LANG:
        remaining = list(turn.required_facts)
        clauses = re.split(r"(?:\.\s+|[;\n]+)", response.strip().removesuffix("."))
        for raw in clauses:
            clause = _norm(raw)
            match = next((f for f in remaining if _matches(clause, f, rec.language)), None)
            if match is None:
                if ":" in clause or re.search(r"\d", clause):
                    errors.append("extra_or_incorrect_claim")
                break
            remaining.remove(match)
        else:
            verified = not remaining
            if remaining:
                errors.append("missing_claim")
    elif not turn.required_facts:
        verified = bool(turn.expected_meaning and _norm(response) == _norm(turn.expected_meaning))
    verdict = "fail" if errors else "pass" if verified else "unresolved"
    return dict(verdict=verdict, errors=errors, decision_covered=decision, prompt_covered=prompt)

