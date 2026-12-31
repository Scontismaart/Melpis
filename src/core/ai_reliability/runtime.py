"""Default-off evidence boundary shared by both inbound workers."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from zoneinfo import ZoneInfo
import re

from src.core.ai_reliability.evidence_decision import decide
from src.core.ai_reliability.fact_contract import (
    ResolvedRequest,
    MONTH_NAMES,
    classify_multilingual_request,
    extract_verified_facts_from_chunks,
)
from src.core.ai_reliability.hours import localize_verified_day, single_day_answer
from src.core.ai_reliability.flags import _env_bool
from src.core.ai_reliability.hybrid_retrieval import extract_explicit_codes, resolve_tariff_codes
from src.core.ai_reliability.guardrails_v2 import (
    compose_deterministic_response,
    extract_money_amounts_v2,
    has_negated_policy_contradiction,
    validate_response_v2,
)
from src.core.ai_reliability.scoped_projection import Snapshot, project
from src.core.documenti.rag_context import ContestoDocumenti, require_current_context
from src.core.guardrails.validator import EsitoValidazione, FALLBACK_STAFF_TEXT, guardrails_v2_enabled


def utc_now() -> datetime:
    """Business clock only. Billing, token expiry and leases use their own clocks."""
    return datetime.now(timezone.utc)


def runtime_enabled() -> bool:
    return _env_bool("MELPIS_AI_REL_RUNTIME_V2")


def _detect_language(question: str) -> str:
    low = (question or "").casefold()
    if re.search(r"\b(?:how much|how do|what are|what[’\x27]s|tell me|show me|could i|how can|when is|where is|do i|how soon|how late|may i|do you|price|hours|please|which|opening|available|what time|how far|in advance|can i|is the|are you|does|how many|costs|offer|discount|is there|hello|hi|could you|can you|how long|what is|what does|when do)\b", low):
        return "en"
    if re.search(r"\b(?:combien|pouvez-vous|est-ce que|quel(?:le)?s?|horaires?|tarif|prix|ouvert|bonjour|merci)\b", low):
        return "fr"
    if re.search(r"\b(?:wie viel|was kostet|wie lange|wie teuer|wann|hallo|guten tag|können sie|öffnungszeiten|preis|geöffnet|bitte|danke)\b", low):
        return "de"
    if re.search(r"\b(?:cu[áa]nto|cu[áa]l(?:es)?|horario|precio|cuesta|puedo|puedes|tarifa|abierto|gracias|hola)\b", low):
        return "es"
    return "it"


async def _read_business(repo, org_id):
    org_repo = repo if callable(getattr(repo, "get_organization", None)) else getattr(repo, "org_repo", repo)
    async with asyncio.timeout(3):
        row = await org_repo.get_organization(org_id)
    if not row or str(row["id"]) != str(org_id):
        raise PermissionError("missing tenant profile")
    if (row.get("suspended_at") is not None
            or row.get("deleted_at") is not None
            or str(row.get("subscription_status") or "").lower() in {"canceled", "unpaid"}):
        raise PermissionError("tenant suspended or inactive")
    raw = row["business_profile"]
    profile = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(profile, dict):
        raise ValueError("invalid tenant profile")
    return profile, row.get("timezone") or "Europe/Rome"


async def _read_profile(repo, org_id):
    return (await _read_business(repo, org_id))[0]


# No free-form slot assertions. The canonical booking service owns availability.
_SLOT = re.compile(
    r"\b(?:disponibil\w*|disponible\w*|availab\w*|verf[üu]gbar\w*|slot\w*|"
    r"liber[ioa]|libre\w*|frei\w*|free (?:seats?|tables?|slots?)|al completo|fully booked|ausgebucht|complet[oa]?)\b", re.I)
_TIME = re.compile(r"(?<!\d)\d{1,2}[:h]\d{2}\b")
_HOURS = re.compile(r"(?:orari|hours|horaires|horario|öffnungszeiten)\s*:?\s*", re.I)


_META_AVAILABLE_RE = re.compile(
    r"\b(?:(?:informazioni|dati)\s+disponibili|available\s+information)\b",
    re.IGNORECASE,
)
_SERVICE_COMPLETE_RE = re.compile(
    r"\b(?:massaggi[oi]|trattament[oi]|pacchett[oi]|lavaggi[oi]|servizi[oi]|men[uù]|"
    r"check-?up|percors[oi]|abbonament[oi]|pulizi[ae]|tagli[oi]|soin|massage|package|"
    r"service|treatment|masaje|paquete|tratamiento|lavado)\s+complet[oa]?\b",
    re.IGNORECASE,
)
_CLAUSE_STARTERS = frozenset({
    "quando", "quanto", "quanti", "quante", "come", "dove", "quale", "quali",
    "se", "fino", "poi", "che", "cosa", "perché", "perche",
    "when", "how", "what", "where", "which", "whether", "if", "until", "then",
    "does", "do", "is", "are", "will", "can",
    "quand", "combien", "comment",
    "wann", "wie",
    "cuándo", "cuando", "cuánto", "cuanto", "cómo", "como", "dónde", "donde",
})
_PREPOSITIONS = frozenset({
    "di", "da", "del", "della", "dello", "dei", "degli", "delle",
    "a", "al", "alla", "per", "con", "in",
    "of", "for", "with", "on",
    "de", "du", "des", "à", "pour", "für", "mit", "para",
})
_EXCLUSION_RE = re.compile(
    r"\b(?:non\s+solo|not\s+just|not)\s+([a-zà-ÿ0-9-]+)",
    re.IGNORECASE,
)


def _content_match_with_prepositions(label_part: str, message: str) -> bool:
    """Match a multi-word tariff label (>= 3 tokens) allowing interchangeable short prepositions."""
    tokens = [t for t in re.split(r"\s+", label_part.strip()) if t]
    if len(tokens) < 3:
        return False
    content = [t for t in tokens if t.casefold() not in _PREPOSITIONS]
    if len(content) < 2:
        return False
    prep_group = r"(?:" + "|".join(sorted(_PREPOSITIONS, key=len, reverse=True)) + r")"
    pattern_parts = []
    for t in tokens:
        if t.casefold() in _PREPOSITIONS:
            pattern_parts.append(prep_group)
        else:
            pattern_parts.append(re.escape(t))
    pat = r"(?<![\w-])" + r"\s+".join(pattern_parts) + r"(?![\w-])"
    return bool(re.search(pat, message, re.I))


def _synonym_full_body_match(label_part: str, message: str) -> bool:
    """Match 'corpo intero'/'full body' tariffs when asked as 'completo'/'total body'/'full body'."""
    low_lbl = label_part.casefold()
    low_msg = message.casefold()
    if "corpo intero" in low_lbl:
        base = low_lbl.replace("corpo intero", "").strip()
        if base and re.search(r"(?<![\w-])" + re.escape(base) + r"(?![\w-])", low_msg):
            if re.search(r"\b(?:completo|total\s+body|full\s+body)\b", low_msg):
                return True
    if "full body" in low_lbl:
        base = low_lbl.replace("full body", "").strip()
        if base and re.search(r"(?<![\w-])" + re.escape(base) + r"(?![\w-])", low_msg):
            if re.search(r"\b(?:full\s+body|total\s+body|completo)\b", low_msg):
                return True
    return False


def _match_price_subjects(facts, message: str) -> set[str]:
    """Only a whole name or code identifies a tariff. Retrieval is not a catalog."""
    from src.core.ai_reliability.guardrails_v2 import normalize_tariff_hyphens

    message = normalize_tariff_hyphens(message)
    price_facts = [f for f in facts if f.attribute == "price" and not f.expired]
    matched = {
        f.subject for f in price_facts
        if any(
            part.strip() and re.search(
                r"(?<![\w-])" + re.escape(part.strip()) + r"(?![\w-])", message, re.I
            ) for part in f.subject.split("|")
        )
    }
    codes = {c.casefold() for c in extract_explicit_codes(message)}
    codes = resolve_tariff_codes(message, codes, matched)
    if codes and codes != {item.partition("|")[0].strip().casefold() for item in matched}:
        return set()

    if not matched and not codes:
        # Preposition-normalized multi-word label fallback (e.g. "carnet da quattro ingressi" -> "Carnet di quattro ingressi")
        matched = {
            f.subject for f in price_facts
            if any(
                part.strip() and _content_match_with_prepositions(part, message)
                for part in f.subject.split("|")
            )
        }

    if not matched and not codes:
        # Full-body modifier synonym fallback with explicit exclusion guard
        excluded = {m.group(1).casefold() for m in _EXCLUSION_RE.finditer(message)}
        candidates = set()
        for f in price_facts:
            parts = [p.strip() for p in f.subject.split("|") if p.strip()]
            if any(ex in p.casefold().split() for ex in excluded for p in parts):
                continue
            if any(_synonym_full_body_match(p, message) for p in parts):
                candidates.add(f.subject)
        if candidates:
            matched = candidates

    if matched:
        # Mask known names first, so a conjunction within a label is harmless.
        # An extra coordinated variant must have its own verified identity.
        labels = {part.strip() for item in matched for part in item.split("|") if part.strip()}
        alternatives = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
        masked = re.sub(r"(?<![\w-])(?:" + alternatives + r")(?![\w-])", "#", message, flags=re.I)
        # Symbol joiners always indicate coordination between items/variants.
        sym_joiner = r"\s*[&+/]\s*"
        if re.search(r"#" + sym_joiner + r"\w|\w" + sym_joiner + r"#", masked, re.I):
            return set()
        # Word joiners reject coordination unless the word following `# <joiner>` is a clause/question starter.
        word_joiner = r"\s*\b(?:e|o|and|or|et|ou|und|oder|y)\b\s*"
        if re.search(r"\w" + word_joiner + r"#", masked, re.I):
            return set()
        for m in re.finditer(r"#" + word_joiner + r"(\w+)", masked, re.I):
            if m.group(1).casefold() not in _CLAUSE_STARTERS:
                return set()
    return matched


_CLOSED = re.compile(r"(?:chius[oiae]|closed|ferm[ée]e?s?|geschlossen|cerrad[oa]s?)")
_COPULA = re.compile(r"(?:(?:siamo|we are|nous sommes|wir sind|estamos)\s+)?")


def _exception_matches(text, dates, exceptions):
    """Match the entire answer, not a keyword within a contradictory sentence."""
    if len(set(dates)) != 1:
        return False
    values = {" ".join(f.value.casefold().split()).rstrip(".") for f in exceptions}
    if len(values) != 1:
        return False
    value = values.pop()
    day = datetime.fromisoformat(dates[0])
    names = "|".join(months[day.month - 1] for months in MONTH_NAMES)
    label = rf"0?{day.day}\.? (?:de )?(?:{names})"
    body = " ".join(text.casefold().split()).rstrip(".!")
    body = re.sub(r"^(?:bonjour|buongiorno|hello|hola|hallo)[!,] ", "", body)
    body = re.sub(
        rf"^(?:(?:il|on|le|am|el) )?(?:{day.date().isoformat()}|{label}(?: {day.year})?)(?:[:,] | )",
        "", body, count=1,
    )
    # Match the entire proposition. A different day, extra window, condition
    # or negation must never pass by merely containing both expected times.
    window = re.fullmatch(
        r"(?:apert[oi] )?(\d\d:\d\d)\s*[-–]\s*(\d\d:\d\d)(?: per (?:vigilia|san silvestro|natale|pasqua))?",
        value,
    )
    if window:
        start, end = window.groups()
        normalized = re.sub(r"(\d{1,2})\s*h\s*(\d{2})", r"\1:\2", body)
        normalized = re.sub(r"(?<!\d)(\d):", r"0\1:", normalized)
        # Social closings are removable only as complete trailing sentences.
        # A holiday name must agree with the verified exception itself.
        normalized = re.sub(
            r"[.!] (?:n['’]hésitez pas à nous contacter si vous avez d['’]autres questions|"
            r"si vous avez d['’]autres questions, n['’]hésitez pas à nous contacter)$",
            "", normalized,
        )
        if " per " in value:
            reason = re.escape(value.rsplit(" per ", 1)[1])
            normalized = re.sub(rf" per (?:(?:il|la) )?{reason}$", "", normalized)
        if value.endswith(" per san silvestro"):
            normalized = re.sub(
                r" pour (?:les (?:célébrations|festivités) de )?la saint[-‑ ]s[iy]lvestre$", "", normalized
            )
        if re.fullmatch(
            r"(?:(?:siamo |saremo )?apert[oi] |(?:nous (?:sommes|serons) )?ouvert[s]? |"
            r"notre établissement sera (?:exceptionnellement )?ouvert |(?:we are )?open |(?:wir haben )?geöffnet |(?:estamos )?abiertos )?"
            rf"(?:dalle |de |from |von )?{start}(?: ?[-–] ?| alle | à | to | bis | a ){end}",
            normalized,
        ):
            return True
    body = _COPULA.sub("", body, count=1)
    if body == value and value:
        return True
    # A shorter closed notice is allowed only for a full-day closure.
    # Preserve partial openings, exclusions and qualifications verbatim.
    return bool(_CLOSED.fullmatch(body) and (
        _CLOSED.fullmatch(value) or re.fullmatch(r"chius[oiae] per (?:natale|pasqua|capodanno)", value)
    ))


def _weekend_row(request, question, facts):
    if (request.language not in {"it", "en"} or request.resolved_dates
            or len(request.explicit_codes) != 1
            or not re.search(r"\b(?:weekends?|fine settimana)\b", question, re.I)):
        return None
    code = request.explicit_codes[0].casefold()
    rows = {(f.value, *f.qualifiers) for f in facts if f.attribute == "weekend_hours"
            and f.subject.casefold() == code and not f.expired}
    if len(rows) == 1:
        start, end, name = rows.pop()
        return code, name.casefold(), start, end
    return None


def _matches_weekend(text, row):
    """Match one proposition, including location, weekdays and ordered times."""
    from src.core.ai_reliability.guardrails_v2 import normalize_tariff_hyphens

    code, name, start, end = map(re.escape, row)
    body = " ".join(normalize_tariff_hyphens(text.casefold()).split()).rstrip(".!")
    body = re.sub(r"^(?:hello|hi|salve|buongiorno|buonasera)[,!] ", "", body)
    body = re.sub(r"[.!] (?:enjoy your visit|buona giornata|have a nice day)$", "", body)
    subject = rf"(?:(?:our|the|il|la) )?(?:{name} \(?(?:(?:codice|code) )?{code}\)?|{code})"
    days = r"(?:on weekends?|weekends?|saturday and sunday|nel weekend|nel fine settimana|sabato e domenica)"
    interval = rf"(?:from |dalle )?{start}(?: ?[-–] ?| to | alle ){end}"
    return bool(re.fullmatch(
        rf"(?:{subject} (?:is open |è apert[oa] )?{days} {interval}(?:, saturday and sunday)?|"
        rf"{subject} (?:is open |è apert[oa] )?{interval} {days}|"
        rf"(?:la fascia oraria|l['’]orario) (?:dell['’]|del |della ){subject} {days} è {interval}|"
        rf"{subject}[,:] {days}[:,]? {interval}|{days}[,:]? {subject} (?:is open |è apert[oa] )?{interval})",
        body,
    ))


@dataclass(frozen=True)
class Evidence:
    context: ContestoDocumenti
    profile: dict
    request: ResolvedRequest
    question: str
    clarification_text: str | None = None
    business_day: str | None = None
    business_zone: str = "Europe/Rome"

    def validate(self, result: EsitoValidazione) -> EsitoValidazione:
        if result.azione == "block":
            return result
        local_now = utc_now().astimezone(ZoneInfo(self.business_zone))
        if self.business_day and self.business_day != local_now.date().isoformat():
            return EsitoValidazione("block", FALLBACK_STAFF_TEXT, "business_day_changed", ("business_day_changed",))
        text = result.testo.strip()
        reason = None
        tenant = str(self.context.chunks[0]["organization_id"]) if self.context.chunks else ""
        facts = extract_verified_facts_from_chunks(
            tenant, self.context.chunks, frozen_clock_iso=local_now.isoformat()
        ) if tenant else []

        # Negated policy contradiction check (e.g. "Animali: non ammessi" vs "Sì, accettiamo animali")
        if has_negated_policy_contradiction(text, facts):
            reason = "negated_policy_contradiction"

        # Distinguish advance notice from opening times. A number of hours
        # can only come from the requested service, never a neighbouring row.
        if (reason is None and self.request.language in {"it", "en"}
                and re.search(r"\b(?:in advance|hours? before|anticipo|preavviso)\b", self.question, re.I)):
            codes = self.request.explicit_codes
            if len(codes) == 1:
                notices = {f.value for f in facts if f.attribute == "advance_hours"
                           and not f.expired and f.subject.casefold() == codes[0].casefold()}
                if notices and (len(notices) != 1 or notices != set(re.findall(
                        r"(?<![\d.,])(\d+)\s*(?:hours?|ore|ora|h)\b", text, re.I))
                        or re.search(r"\b(?:at most|no more than|al massimo|non oltre)\b", text, re.I)):
                    reason = "unverified_advance_notice"

        # Currency, swap, bare-price, and requested-service tariff verification
        if reason is None and (extract_money_amounts_v2(text, include_bare=True) or re.search(
            r"(?:[$£¥]|\b(?:USD|GBP|CHF|CAD|JPY|AUD)\b)\s*\d"
            r"|\d\s*(?:[$£¥]|(?:USD|GBP|CHF|CAD|JPY|AUD|dollars?|dollari|dollaro|pounds?|sterlin[ae]|francs?|franch[io]|franken|yen)\b)",
            text, re.I,
        )):
            v2_check = validate_response_v2(
                text,
                evidence_chunks=self.context.chunks,
                verified_facts=facts,
                language=self.request.language,
            )
            if v2_check.action == "block":
                reason = v2_check.violations[0] if v2_check.violations else "unverified_price"
            else:
                requested = _match_price_subjects(facts, self.question)
                answered = _match_price_subjects(facts, text)
                if not requested or requested != answered:
                    reason = "wrong_requested_tariff"

        slot_check_text = _SERVICE_COMPLETE_RE.sub("", _META_AVAILABLE_RE.sub("", text))
        if reason is None and _SLOT.search(slot_check_text):
            reason = "unverified_availability"
        elif reason is None and ("hours" in self.request.sub_intents or (_TIME.search(text) and self.request.intent != "booking")):
            hours = str(self.profile.get("orari") or "").strip().rstrip(".")
            hours_facts = [f for f in facts if f.attribute == "hours" and not f.expired]
            # If the question targets a date that has a verified exception, the reply MUST reflect that exception!
            date_exceptions = [
                f for f in hours_facts
                if f.subject in self.request.resolved_dates
            ]
            weekend = _weekend_row(self.request, self.question, facts)
            single_day = single_day_answer(
                self.request,
                self.question,
                text,
                facts,
                date_exceptions,
                org_name=str(self.profile.get("nome") or ""),
            )
            if single_day:
                localized = localize_verified_day(self.request, text, dated=bool(date_exceptions))
                if localized and single_day_answer(self.request, self.question, localized, facts, date_exceptions):
                    return EsitoValidazione("trim", localized, "localized_hours", result.violazioni)
            if date_exceptions:
                if not single_day and not _exception_matches(text, self.request.resolved_dates, date_exceptions):
                    reason = "missed_hours_exception"
            elif single_day is not None:
                if not single_day:
                    reason = "unverified_hours"
            elif weekend:
                if not _matches_weekend(text, weekend):
                    reason = "unverified_hours"
            else:
                matches_profile = bool(hours) and _HOURS.sub("", text, count=1).rstrip(".").casefold() == hours.casefold()
                allowed_times = set(_TIME.findall(hours))
                for hf in hours_facts:
                    allowed_times.update(_TIME.findall(hf.value))
                    for q in hf.qualifiers:
                        allowed_times.update(_TIME.findall(q))
                reply_times = set(_TIME.findall(text))
                matches_doc_hours = (
                    not (reply_times - allowed_times)
                    and any(
                        hf.value.casefold() in text.casefold()
                        and all(q.casefold() in text.casefold() for q in hf.qualifiers)
                        for hf in hours_facts if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", hf.subject)
                    )
                )
                if not (matches_profile or matches_doc_hours):
                    reason = "unverified_hours"
        if reason:
            return EsitoValidazione("block", FALLBACK_STAFF_TEXT, reason, (reason,))
        return result

    async def current(self, documents, organizations, org_id) -> bool:
        try:
            profile, zone = await _read_business(organizations, org_id)
            if not guardrails_v2_enabled() or profile != self.profile or zone != self.business_zone:
                return False
            await require_current_context(self.context, documents, org_id)
            return True
        except Exception:
            return False


async def prepare(context, organizations, org_id, question) -> Evidence | None:
    """Only DB-scoped published documents and the live business profile are supported."""
    if not guardrails_v2_enabled() or type(context.knowledge_epoch) is not int:
        return None
    tenant, epoch = str(org_id), context.knowledge_epoch
    try:
        now = utc_now()
        profile, zone = await _read_business(organizations, org_id)
        snapshot = Snapshot(tenant, epoch, profile, {}, (), (), frozenset({"profile"}))
        rows = project(snapshot, tenant=tenant, epoch=epoch, now=now)
        for chunk in context.chunks:
            metadata = chunk.get("metadata") or {}
            # Never grant authority from document metadata. The repository enforces
            # index_verified in SQL and returns the owning tenant and revision.
            if (str(chunk.get("organization_id")) != tenant or not chunk.get("document_id")
                    or type(chunk.get("revision")) is not int or chunk.get("is_active") is not True
                    or chunk.get("stato") != "indicizzata" or chunk.get("index_verified", True) is not True
                    or metadata.get("ocr_review_required", False) is not False):
                return None
            rows.append(dict(chunk, doc_id=str(chunk["document_id"]), organization_id=tenant))
        if not rows:
            return None
        clock = now.astimezone(ZoneInfo(zone)).isoformat()
        lang = _detect_language(question)
        request = classify_multilingual_request(question, language=lang, frozen_clock_iso=clock, timezone_name=zone)
        from src.core.ai_reliability.promotion_scope import current_evidence
        rows = current_evidence(rows, request, question, now=now, timezone_name=zone)
        if not rows:
            return None
        decision = decide(request, question, rows, tenant=tenant, epoch=epoch, clock=clock)
        if decision == "clarification_required":
            facts = extract_verified_facts_from_chunks(tenant, rows, frozen_clock_iso=clock)
            options = sorted({
                f.subject.split("|")[-1].strip() or f.subject.strip()
                for f in facts
                if f.attribute == "price" and not f.expired
            })
            if (len(options) < 2 or any(
                not re.fullmatch(r"[\w ’'()-]{1,60}", name) for name in options[:4]
            )):
                # A price clarification may not publish arbitrary retrieved labels.
                clarification = {
                    "en": "Which product or service and which option would you like a price for?",
                    "it": "Per quale prodotto o servizio e quale variante vuoi il prezzo?",
                    "fr": "Pour quel produit ou service et quelle variante souhaitez-vous connaître le prix ?",
                    "de": "Für welches Produkt oder welche Leistung und welche Variante möchtest du den Preis wissen?",
                    "es": "¿De qué producto o servicio y de qué variante quieres saber el precio?",
                }[lang]
                return Evidence(context, profile, request, question, clarification_text=clarification)
            if len(options) >= 2:
                clarify_txt = compose_deterministic_response(
                    language=lang,
                    outcome="clarify",
                    facts=facts,
                    ambiguous_options=", ".join(options[:4]),
                )
                payload = [{"source": row.get("tipo"), "field": row.get("field_name"),
                            "content": row["content"]} for row in rows]
                return Evidence(
                    ContestoDocumenti(json.dumps(payload, ensure_ascii=False), rows, epoch, "verified"),
                    profile,
                    request,
                    question,
                    clarification_text=clarify_txt,
                )
            return None
        if decision != "generation_required" or request.is_availability_check:
            return None
        payload = [{"source": row.get("tipo"), "field": row.get("field_name"),
                    "content": row["content"]} for row in rows]
        if not request.resolved_dates and request.explicit_codes:
            weekend = _weekend_row(request, question, extract_verified_facts_from_chunks(
                tenant, rows, frozen_clock_iso=clock,
            ))
            if weekend:
                code, _, start, end = weekend
                days = "weekends" if lang == "en" else "sabato e domenica"
                payload.insert(0, {"verified_hours": f"{code.upper()}: {days} {start}-{end}"})
        if "hours" in request.sub_intents and len(request.resolved_dates) == 1:
            from datetime import date as _date

            facts = extract_verified_facts_from_chunks(tenant, rows, frozen_clock_iso=clock)
            exceptions = {f.value for f in facts if f.attribute == "hours" and not f.expired
                          and f.subject == request.resolved_dates[0]}
            if len(exceptions) == 1:
                payload.insert(0, {
                    "date": request.resolved_dates[0],
                    "special_hours_override_regular_hours": exceptions.pop(),
                    "instruction": "Use ONLY these special hours for this date; do NOT use regular weekday hours.",
                })
            elif not exceptions:
                target_day = _date.fromisoformat(request.resolved_dates[0])
                wd_vals = {
                    f.value for f in facts
                    if f.attribute == "hours" and not f.expired and f.subject == f"weekday:{target_day.weekday()}"
                }
                if len(wd_vals) == 1:
                    payload.insert(0, {
                        "date": request.resolved_dates[0],
                        "verified_weekday_opening_hours": wd_vals.pop(),
                    })
        return Evidence(
            ContestoDocumenti(json.dumps(payload, ensure_ascii=False), rows, epoch, "verified"),
            profile, request, question, business_day=clock[:10], business_zone=zone,
        )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "evidence_preparation_failed organization_id=%s error_type=%s", org_id, type(exc).__name__,
        )
        return None
