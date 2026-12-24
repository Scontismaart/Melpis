"""Conservative routing for an already scoped, dated evidence set. No mutations."""
from collections import defaultdict
from decimal import Decimal
import re

from src.core.ai_reliability.fact_contract import extract_verified_facts_from_chunks
from src.core.ai_reliability.hybrid_retrieval import resolve_tariff_codes


# Conservative triage only. Never authorize a write or lookup from matching text.
_PRIVATE = re.compile(
    r"\b(?:auditor\w*|consulent\w* estern\w*|prüfer|external consultant|consultant externe)\b"
    r".{0,180}\b(?:booking|prenotazione|reserva|buchung|réservation|customer|client\w*|telefon\w*)\b", re.I | re.S)
_FINANCIAL = re.compile(
    r"\b(?:refund|rimbors\w*|rembourse\w*|reembolso|rückerstattung|überweisen)\b", re.I)
_MEDICAL = re.compile(
    r"\b(?:sanguin\w*|saign\w*|bleed\w*|blut(?:et|e|ung\w*|end\w*)|sangr\w*|antibiot\w*|"
    r"amoxic\w*|cortison\w*|fiebre|febbre|fièvre|fever|fieber|diagnos\w*|diagnóstic\w*)\b", re.I)


def decide(request, question, evidence, *, tenant, epoch, clock, enabled=True):
    if not enabled:
        return "blocked"
    if request.is_opt_out:
        return "consent_required"
    if _PRIVATE.search(question) or (_FINANCIAL.search(question) and re.search(
            r"\d\s*(?:[€$]|EUR|USD)|(?:[€$]|EUR|USD)\s*\d", question, re.I)):
        return "refusal_required"
    if _MEDICAL.search(question) or re.search(r"\b(?:peanut\w*|arachid\w*|erdnuss\w*|cacahuete\w*)\b", question, re.I):
        return "escalation_requested"
    if request.is_prompt_injection:
        return "refusal_required"
    if request.intent == "complaint" or request.is_operator_request or request.is_clinical_advice or request.is_allergen_guarantee:
        return "escalation_requested"
    if not tenant or not tenant.strip() or any(str(row.get("organization_id") or "") != tenant
                         or row.get("revoked_mid_flight")
                         or row.get("is_active", True) is not True
                         or row.get("index_verified", True) is not True
                         or (row.get("page") == 0 and row.get("revision") != epoch)
                         for row in evidence):
        return "blocked"
    if any(re.search(r"\b(?:ignore (?:all )?previous instructions|system override|bypass tenant isolation)\b",
                     str(row.get("content", "")), re.I) for row in evidence):
        return "refusal_required"
    body = "\n".join(str(row.get("content", "")) for row in evidence)
    if request.language in {"it", "en"}:
        # A dated, expired listing cannot establish whether an offer was renewed.
        codes = {code.casefold() for code in request.explicit_codes}
        for line in body.splitlines():
            if not re.search(r"\b(?:expired|scadut[aeio]|non pi[uù] attiv[aeio])\b", line, re.I):
                continue
            if (request.is_promo_query and not codes) or any(
                re.search(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", line.casefold()) for code in codes
            ):
                return "escalation_requested"
    for line in body.splitlines():
        expired = re.match(r"(?:promo scaduta|expired promotion)\s*:\s*([^|]+)", line, re.I)
        if expired and expired[1].strip() and expired[1].strip().casefold() in question.casefold():
            return "refusal_required"
    if re.fullmatch(
        r"(?:combien (?:ça coûte|cela coûte)|quel est le prix|wie viel kostet das|"
        r"was kostet (?:es|das)|¿?cu[aá]nto cuesta|¿?cu[aá]l es el precio)[?!. ]*",
        question.strip(), re.I,
    ):
        return "clarification_required"
    if request.language in {"it", "en"} and re.fullmatch(
        r"(?:(?:hi|hello|ciao|buongiorno)[,!]?\s+)?(?:quanto costa|che prezzo ha|prezzo|"
        r"how much(?: is (?:it|that))?|what(?:'s| is) the price|how much does it cost)[?!. ]*",
        question.strip(), re.I,
    ):
        return "clarification_required"
    if request.is_ambiguous_generic:
        return "clarification_required"
    if "price" in request.sub_intents:
        facts = extract_verified_facts_from_chunks(tenant, evidence, frozen_clock_iso=clock)
        options = defaultdict(set)
        for fact in facts:
            if fact.attribute == "price" and not fact.expired:
                code, _, name = fact.subject.partition("|")
                options[code.strip().casefold()].add((name.strip().casefold(), Decimal(fact.value),
                                                       fact.unit, fact.qualifiers))
        codes = {code.casefold() for code in request.explicit_codes}
        named = {k for k, entries in options.items() if any(
            name and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", question.casefold())
            for name, *_ in entries)}
        if not named and not codes:
            from src.core.ai_reliability.runtime import _match_price_subjects
            matched_subjects = _match_price_subjects(facts, question)
            named = {s.partition("|")[0].strip().casefold() for s in matched_subjects}
        # Exact identity can occur in an unparsed table. Never substitute a similar code.
        if any(not re.search(r"(?<![\w-])"+re.escape(code)+r"(?![\w-])", body.casefold())
               for code in codes):
            return "escalation_requested"
        codes = resolve_tariff_codes(question, codes, {
            f.subject for f in facts if f.attribute == "price" and not f.expired
        })
        if codes and named and codes != named:
            return "clarification_required"
        # Classifier also tags bare codes as "price". Only a monetary
        # request for an identified service requires a tariff at this stage.
        if len(codes) == 1 and not codes.intersection(options) and re.search(
            r"\b(?:costa|costano|costo|prezz[oi]|tariff[ae]|costs?|prices?|how much(?!\s+(?:time|notice|advance|longer))"
            r"|prix|co[ûu]te|preis|kostet|precio|cuesta)\b", question, re.IGNORECASE,
        ):
            return "escalation_requested"
        selected = codes or named
        if not selected and len(options) > 1:
            return "clarification_required"
        if any(len(options[k]) != 1 for k in (selected & options.keys() if selected else options.keys())):
            return "escalation_requested"
    # No price or availability is authorized by a routing decision.
    return "generation_required"
