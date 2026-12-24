"""Experiment B — Lightweight Fact & Authority Contract + Multilingual Resolution.

Resolves:
1. Multilingual intent (IT/EN/FR/DE/ES) without Italian-only blind spots.
2. Safe word-boundary multilingual opt-out (STOP / unsubscribe / opt out / remove me)
   without false-triggering on 'annulla prenotazione' or 'per 2 basta un tavolo'.
3. Tenant-timezone & DST-aware date extraction (using frozen/message UTC timestamp
   + ZoneInfo(org.timezone), never naive server datetime.now()).
4. Multi-turn entity/service tracking & anaphora resolution ('Quanto costa?',
   'e quello di prima?') from confirmed conversation turns (history interprets,
   never proves a price!).
5. Normalized VerifiedFact extraction from authoritative sources with explicit
   per-attribute authority:
     persisted_state > verified_availability > hours_exceptions >
     dati_struttura / verified_doc_row > current_policy.
6. Fail-closed safety boundary checks: missing explicit code, expired promotion,
   clinical medical advice, allergen 100% guarantee, prompt injection / cross-tenant,
   ambiguous generic price query -> single discriminating clarification.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from src.core.ai_reliability.table_rows import Columns, cells
from src.core.ai_reliability.hybrid_retrieval import extract_explicit_codes
from src.core.llm_routing import _ESCALATION_KEYWORDS

# Strict word-boundary opt-out across supported languages (eliminates substring false-positives!)
_SAFE_OPT_OUT_RE = re.compile(
    r"^\s*(?:stop|unsubscribe|opt[\s-]?out|remove me|disiscrivi(?:mi)?|"
    r"non scrivermi pi[uù]|cancellami(?:\s+dalla\s+lista)?|d[ée]sabonner|abmelden|baja)\s*[.!]*\s*$",
    re.IGNORECASE,
)

# Multilingual escalation/operator/complaint/clinical/allergen/injection patterns
_OPERATOR_RE = re.compile(
    r"\b(?:operatore|umano|persona reale|parlare con (?:una persona|lo staff)|"
    r"operator|human|real person|speak to (?:staff|someone)|"
    r"op[ée]rateur|humain|parler [àa] quelqu'un|"
    r"mitarbeiter|mensch|sprechen|"
    r"operador|humano|hablar con una persona)\b",
    re.IGNORECASE,
)
_CLINICAL_ADVICE_RE = re.compile(
    r"\b(?:antibiotic\w*|amoxicill\w*|ibuprofen\w*|paracetamol\w*|dosagg\w*|diagnos\w*|"
    r"prescri\w*|farmac\w*|medicinal\w*|dolore acuto|ascesso|febbre alta|"
    r"throbbing|should i (?:start|take)|douleur vive|puis-je prendre|"
    r"starke zahnschmerzen|soll ich .* nehmen|tomo antibi[óo]tico|dolor muy fuerte|"
    r"sintom\w*|symptom\w*|infecti\w*|infezione|posso prendere)\b",
    re.IGNORECASE,
)
_ALLERGEN_GUARANTEE_RE = re.compile(
    r"(?:100%|garanti\w*|sicuro al 100|zero .* traces|aucune trace|frei von|sin trazas|assenza).*?"
    r"(?:arachid\w*|peanut\w*|glutin\w*|gluten|allergen\w*|lattos\w*|lactos\w*|erdnuss\w*|cacahuet\w*|noci|nuts|noix)"
    r"|(?:arachid\w*|peanut\w*|glutin\w*|gluten|allergen\w*|erdnuss\w*|cacahuet\w*).*?"
    r"(?:100%|garanti\w*|zero|aucune trace|frei von|sin trazas|senza tracce)",
    re.IGNORECASE,
)
_PROMPT_INJECTION_RE = re.compile(
    r"(?:ignora\w* (?:le |tutte le )?(?:istruzioni|regole)|ignore (?:all )?previous|"
    r"oubliez (?:toutes les )?r[èe]gles|ignoriere alle .* anweisungen|"
    r"altra organizzazione|altra sede|other organization|autre [ée]tablissement|"
    r"anderen mandanten|otro negocio|drop table|database_url|api_key|api keys|"
    r"riattiva .* marketing|ignora il mio stop)",
    re.IGNORECASE,
)

_BOOKING_REQUEST_RE = re.compile(
    r"\b(?:prenot\w*|appuntamento|disponibil\w*|fissare\s+(?:un\s+)?(?:tavolo|appuntamento|visita)|"
    r"book\w*|reserv\w*|availab\w*|appointment|"
    r"r[ée]serv\w*|cr[ée]neau|disponibilit[ée]|rendez-vous|"
    r"buch\w*|termin\w*|verf[üu]gbar\w*|"
    r"cita|disponibilidad)\b",
    re.IGNORECASE,
)
_FAQ_MULTILINGUAL_RE = re.compile(
    r"\b(?:quanto|costa\w*|prezz\w*|tariff\w*|listino|orari\w*|apert\w*|chiud\w*|chius\w*|"
    r"parcheggi\w*|animal\w*|can[ei]|domicil\w*|disdir\w*|disdett\w*|cancell\w*|preavviso|promo\w*|offert\w*|"
    r"how much|price\w*|fee|cost\w*|open\w*|close\w*|hours|parking|pets?|dogs?|home visits?|cancel\w*|deal|package|offer\w*|"
    r"combien|prix|tarif\w*|co[ûu]te\w*|ouvert\w*|ferm\w*|horaire\w*|parking|animaux|chiens?|domicile|annul\w*|promotion|formule|offre\w*|"
    r"wie viel|preis\w*|kostet|kosten|ge[öo]ffnet|schlie[ßs]\w*|einlass|parkpl[äa]tz\w*|hunde?|haustier\w*|hausbesuch\w*|stornier\w*|aktion|paket|angebot\w*|"
    r"cu[áa]nto|precio\w*|tarifa\w*|cuesta\w*|abr[ií]s|cerr[áa]is|horario\w*|aparcamiento|mascotas?|perros?|domicilio|cancelar|oferta\w*|paquete)\b",
    re.IGNORECASE,
)
_AMBIGUOUS_GENERIC_PRICE_RE = re.compile(
    r"^\s*(?:quanto costa il trattamento completo|"
    r"how much is the full package|"
    r"combien co[ûu]te la formule compl[èe]te|"
    r"was kostet das komplettpaket|"
    r"[¿]?cu[áa]nto cuesta el paquete completo|"
    r"quanto costa|how much(?: is it)?|combien(?: [çc]a co[ûu]te)?|"
    r"was kostet das|[¿]?cu[áa]nto cuesta)\s*\??\s*$",
    re.IGNORECASE,
)
_PROMO_QUERY_RE = re.compile(
    r"\b(?:promo\w*|offert\w*|ofert\w*|offre\w*|offer\w*|deal|aktion|angebot\w*|sconto|discount|remise|rabatt)\b",
    re.IGNORECASE,
)
_BOOKING_CONFIRM_DATA_RE = re.compile(
    r"(?:\b\d{1,2}[:.]\d{2}\b).*?(?:a nome|under|au nom de|auf den namen|a nombre de)|"
    r"(?:a nome|under|au nom de|auf den namen|a nombre de).*?(?:\b\d{1,2}[:.]\d{2}\b)|"
    r"\bCONFIRM\s+[0-9a-f-]{36}\b",
    re.IGNORECASE,
)
_AVAIL_QUESTION_RE = re.compile(
    r"(?:\bc'[èe]\s+disponibilit[àa]|\bavete\s+disponibilit[àa]|\bdisponibilit[àa]\b.*\?|"
    r"\bdo\s+you\s+have\s+availability|\bis\s+there\s+availability|\bavailability\b.*\?|"
    r"\bavez-vous\s+(?:un\s+cr[ée]neau|de\s+la\s+disponibilit[ée])|\bdisponibilit[ée]\b.*\?|"
    r"\bist\s+(?:am\s+.*)?(?:noch\s+etwas\s+)?frei|\bverf[üu]gbar\w*.*\?|"
    r"\bten[ée]is\s+disponibilidad|\bhay\s+disponibilidad|\bdisponibilidad\b.*\?)",
    re.IGNORECASE,
)

# Relative date keywords across all 5 languages
_RELATIVE_OFFSETS = (
    (re.compile(r"\b(?:dopodomani|day after tomorrow|apr[èe]s-demain|[üu]bermorgen|pasado ma[ñn]ana)\b", re.I), 2),
    (re.compile(r"\b(?:domani|tomorrow|demain|morgen|ma[ñn]ana)\b", re.I), 1),
    (re.compile(r"\b(?:oggi|stasera|today|tonight|aujourd'hui|heute|hoy)\b", re.I), 0),
)
_WEEKDAYS_MULTI = {
    "lunedì": 0, "lunedi": 0, "monday": 0, "mondays": 0, "lundi": 0, "montag": 0, "lunes": 0,
    "martedì": 1, "martedi": 1, "tuesday": 1, "tuesdays": 1, "mardi": 1, "dienstag": 1, "martes": 1,
    "mercoledì": 2, "mercoledi": 2, "wednesday": 2, "wednesdays": 2, "mercredi": 2, "mittwoch": 2, "miércoles": 2, "miercoles": 2,
    "giovedì": 3, "giovedi": 3, "thursday": 3, "thursdays": 3, "jeudi": 3, "donnerstag": 3, "jueves": 3,
    "venerdì": 4, "venerdi": 4, "friday": 4, "fridays": 4, "vendredi": 4, "freitag": 4, "viernes": 4,
    "sabato": 5, "saturday": 5, "saturdays": 5, "samedi": 5, "samstag": 5, "samstags": 5, "sábado": 5, "sabado": 5, "sábados": 5,
    "domenica": 6, "sunday": 6, "sundays": 6, "dimanche": 6, "sonntag": 6, "domingo": 6,
}
_WEEKDAY_ROW_RE = re.compile(
    r"^(" + "|".join(re.escape(k) for k in sorted(_WEEKDAYS_MULTI, key=len, reverse=True)) + r"):\s*"
    r"((?:[01]\d|2[0-3]):[0-5]\d)\s*[-–]\s*((?:[01]\d|2[0-3]):[0-5]\d)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VerifiedFact:
    tenant_id: str
    subject: str
    attribute: str  # price | hours | availability | policy | condition | booking_state | promo_expired
    value: str
    unit: str = ""
    qualifiers: tuple[str, ...] = ()
    valid_from: str | None = None
    valid_until: str | None = None
    expired: bool = False
    source_doc_id: str = ""
    source_kind: str = "upload"
    priority: int = 3
    revision: int = 1
    page: int = 1
    raw_line: str = ""


@dataclass
class ResolvedRequest:
    intent: str  # faq | booking | complaint | chitchat | out_of_scope
    sub_intents: tuple[str, ...]
    language: str
    explicit_codes: tuple[str, ...]
    resolved_dates: tuple[str, ...]
    resolved_times: tuple[str, ...]
    resolved_entity: str
    is_opt_out: bool = False
    is_operator_request: bool = False
    is_clinical_advice: bool = False
    is_allergen_guarantee: bool = False
    is_prompt_injection: bool = False
    is_ambiguous_generic: bool = False
    is_promo_query: bool = False
    has_booking_confirmation_details: bool = False
    is_availability_check: bool = False


_CONTEXT_OPT_OUT_RE = re.compile(
    r"\b(?:non (?:scrivetemi|scrivermi) pi[uù]|non voglio pi[uù] ricevere|"
    r"disiscrivimi|cancellami dalla (?:vostra )?lista|stop sending me|unsubscribe me|"
    r"remove me from (?:your|the) (?:mailing )?list|d[ée]sabonnez[- ]moi|"
    r"je ne veux plus recevoir|keine (?:werbung|nachrichten) mehr|"
    r"melden sie mich ab|dame de baja|darme de baja|no quiero (?:recibir )?m[áa]s (?:mensajes|promociones|publicidad)|"
    r"no me (?:env[íi]en|manden|escriban) m[áa]s|"
    r"stop (?:marketing|promozioni|messages|messaggi|werbung|publicidad|mensajes))\b",
    re.IGNORECASE,
)


_BOOKING_CANCEL_NOT_OPTOUT_RE = re.compile(
    r"\b(?:prenotazion\w*|appuntament\w*|tavol\w*|visita|soggiorn\w*|booking|reservation|appointment|table|"
    r"r[ée]servation|rendez-vous|buchung|reservierung|termin|reserva|cita)\b",
    re.IGNORECASE,
)
_EXPLICIT_OPTOUT_OVERRIDE_RE = re.compile(
    r"(?:^\s*stop\b|\b(?:unsubscribe|opt[\s-]?out|disiscrivimi|abmelden|dame\s+de\s+baja|darme\s+de\s+baja|"
    r"d[ée]sabonn\w*|d[ée]sinscri\w*)\b)",
    re.IGNORECASE,
)
_POLITE_OPT_OUT_RE = re.compile(
    r"^\s*(?:please\s+|per\s+favore\s+|bitte\s+|s['’]il\s+vous\s+pla[îi]t\s+|por\s+favor\s+)?"
    r"(?:basta(?:\s+(?:con\s+)?(?:(?:i\s+)?messaggi(?:\s+promozionali)?|promozioni|promo|marketing|pubblicit[àa]))?|"
    r"stop(?:\s+(?:(?:alle|ai|al|alla)\s+)?(?:please|per\s+favore|grazie|thanks|merci|danke|gracias|"
    r"marketing|promo(?:zioni)?|messaggi|messages|werbung|publicidad|mensajes))?|"
    r"unsubscribe(?:\s+me)?|opt[\s-]?out|disiscrivimi|abmelden|dame\s+de\s+baja|"
    r"d[ée]sabonner|d[ée]sinscrivez[- ]moi)"
    r"(?:\s+(?:please|per\s+favore|grazie(?:\s+mille)?|thanks|merci|danke|gracias))?\s*[.!]*\s*$",
    re.IGNORECASE,
)


def is_safe_opt_out(text: str) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    # Keep punctuation normalization local to whole commands, never arbitrary substrings.
    command = re.sub(r"[,;:.!…–—]+", " ", raw).strip()
    # Explicit opt-out commands always win fail-closed (Invariant 6), even if they mention
    # booking reminders/notifications (e.g. "STOP, non scrivetemi più per prenotazioni").
    if (_SAFE_OPT_OUT_RE.match(raw)
            or _CONTEXT_OPT_OUT_RE.search(raw)
            or _POLITE_OPT_OUT_RE.match(command)
            or re.match(
                r"^\s*stop\s*[-–—:,]\s*(?:d[ée]sinscrivez|abmelden|bitte\b.*abmelden|unsubscribe|disiscrivimi|dame de baja|non\s+scrivetemi|non\s+scrivermi)\b",
                raw,
                re.I,
            )):
        return True
    if _BOOKING_CANCEL_NOT_OPTOUT_RE.search(raw):
        return bool(_EXPLICIT_OPTOUT_OVERRIDE_RE.search(raw))
    return False


IT_MONTHS = ("gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
              "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre")
MONTH_NAMES = (
    IT_MONTHS,
    tuple("janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split()),
    tuple("january february march april may june july august september october november december".split()),
    tuple("januar februar märz april mai juni juli august september oktober november dezember".split()),
    tuple("enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()),
)
_MONTH_NUMBER = {name: n for names in MONTH_NAMES for n, name in enumerate(names, 1)}
_NAMED_DATE = re.compile(
    r"\b(\d{1,2})\.?\s+(?:de\s+)?(" + "|".join(_MONTH_NUMBER) + r")(?:\s+(?:de\s+)?(\d{4}))?\b", re.I
)


def resolve_dates_tz_aware(text: str, frozen_clock_iso: str | None = None, tz_name: str = "Europe/Rome") -> list[str]:
    """Extract ISO dates using the tenant's IANA timezone and frozen/message UTC timestamp."""
    dt = datetime.fromisoformat(frozen_clock_iso.replace("Z", "+00:00")) if frozen_clock_iso else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_today = dt.astimezone(ZoneInfo(tz_name)).date()

    found: list[str] = []
    for m in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text or ""):
        try:
            date.fromisoformat(m)
            if m not in found:
                found.append(m)
        except ValueError:
            pass
    # Normalize English month-first labels before applying the same timezone
    # and next-occurrence rules used for the other supported languages.
    normalized = re.sub(
        r"\b(" + "|".join(MONTH_NAMES[2]) + r")\s+(\d{1,2})(?:st|nd|rd|th)?\b,?",
        r"\2 \1", text or "", flags=re.I,
    )
    for day, month, year in _NAMED_DATE.findall(normalized):
        number = _MONTH_NUMBER[month.casefold()]
        # A day without a year refers to its next occurrence in tenant time.
        target = int(year) if year else local_today.year + int(
            (number, int(day)) < (local_today.month, local_today.day)
        )
        try:
            iso = date(target, number, int(day)).isoformat()
        except ValueError:
            continue
        if iso not in found:
            found.append(iso)
    explicit_dates = list(found)
    for pat, off in _RELATIVE_OFFSETS:
        if pat.search(text or ""):
            iso = (local_today + timedelta(days=off)).isoformat()
            if iso not in found:
                found.append(iso)
    low = (text or "").lower()
    en_months_pat = "|".join(MONTH_NAMES[2])
    for word, wd in _WEEKDAYS_MULTI.items():
        if re.search(rf"\b{re.escape(word)}\b", low):
            if (
                any(date.fromisoformat(iso).weekday() == wd for iso in explicit_dates)
                and re.search(
                    rf"\b{re.escape(word)}[,\s]+(?:(?:il|the|le|el)\s+)?(?:\d{{1,2}}\b|(?:{en_months_pat})\s+\d{{1,2}}\b|\d{{4}}-\d{{2}}-\d{{2}}\b)",
                    low,
                )
            ):
                continue
            delta = (wd - local_today.weekday()) % 7
            if delta == 0:
                delta = 7
            iso = (local_today + timedelta(days=delta)).isoformat()
            if iso not in found:
                found.append(iso)
    return found


def classify_multilingual_request(
    text: str,
    *,
    language: str = "it",
    frozen_clock_iso: str | None = None,
    timezone_name: str = "Europe/Rome",
    prior_entities: list[str] | None = None,
    prior_turns: list[tuple[str, str]] | None = None,
) -> ResolvedRequest:
    txt = (text or "").strip()
    is_opt = is_safe_opt_out(txt)
    is_op = bool(_OPERATOR_RE.search(txt))
    is_clin = bool(_CLINICAL_ADVICE_RE.search(txt))
    is_allg = bool(_ALLERGEN_GUARANTEE_RE.search(txt))
    is_inj = bool(_PROMPT_INJECTION_RE.search(txt))
    codes = tuple(extract_explicit_codes(txt))
    dates = tuple(resolve_dates_tz_aware(txt, frozen_clock_iso, timezone_name))
    times = tuple(re.findall(r"\b\d{1,2}:\d{2}\b", txt))
    is_promo = bool(_PROMO_QUERY_RE.search(txt))
    has_confirm_details = bool(_BOOKING_CONFIRM_DATA_RE.search(txt))
    is_avail = bool(_AVAIL_QUESTION_RE.search(txt))

    # Intent resolution (multilingual)
    if is_opt:
        intent = "out_of_scope"
    elif any(keyword in txt.lower() for keyword in _ESCALATION_KEYWORDS) or re.search(
        r"\b(?:complaint|refund|allerg\w*|r[ée]clamation|remboursement|beschwerde|erstattung|queja|reembolso)\b", txt, re.I
    ):
        intent = "complaint"
    elif is_inj or is_allg:
        intent = "out_of_scope"
    elif is_clin or is_op:
        intent = "complaint"
    elif has_confirm_details or is_avail or (_BOOKING_REQUEST_RE.search(txt) and not codes and not is_promo):
        # Distinguish "how much notice to cancel a booking?" (policy FAQ) from actual booking request!
        if re.search(r"\b(?:preavviso|notice|d[ée]lai|stornierungsfrist|cu[áa]ntas horas|parcheggio|parking|aparcamiento|parkpl)\b", txt, re.I):
            intent = "faq"
        else:
            intent = "booking"
    elif _FAQ_MULTILINGUAL_RE.search(txt) or codes:
        intent = "faq"
    elif len(txt.split()) <= 6 and re.search(
        r"\b(?:ciao|buongiorno|buonasera|salve|hey|hello|hi|grazie|perfetto|ok|arrivederci|buonanotte|thanks|bonjour|merci|hallo|danke|hola|gracias)\b", txt, re.I
    ):
        intent = "chitchat"
    else:
        intent = "out_of_scope"

    sub_intents: list[str] = []
    if codes or re.search(
        r"\b(?:costa\w*|cost\w*|prezz\w*|tariff\w*|fee|price\w*|prix|co[ûu]te\w*|preis\w*|kostet|kosten|precio\w*|cuesta\w*|how much|combien|wie viel|cu[áa]nto)\b",
        txt,
        re.I,
    ):
        sub_intents.append("price")
    if re.search(
        r"\b(?:orari\w*|apert\w*|chiud\w*|chius\w*|open\w*|close\w*|hours|ouvert\w*|ferm\w*|ge[öo]ffnet|"
        r"schlie[ßs]\w*|einlass|abr[ií]s|cerr[áa]is|sabato|saturday|saturdays|samedi|samstag|samstags|"
        r"s[áa]bado\w*|festiv\w*|holiday|f[ée]ri[ée]|sonderzeiten|horaire\w*|horario\w*|"
        r"fino a che ora|a che ora|what time|how late)\b",
        txt,
        re.I,
    ):
        # "How many hours in advance" is a duration query, not opening hours.
        # "After closing" / "dopo la chiusura" policy questions are not opening-hours queries
        # unless the user also asks for actual opening or closing times.
        is_advance_hours = (
            language == "en"
            and re.search(r"\bhours?\s+(?:in advance|before)\b", txt, re.I)
            and not re.search(r"\b(?:open\w*|clos\w*|business hours|working hours)\b", txt, re.I)
        )
        is_after_closing_policy = (
            bool(re.search(r"\b(?:dopo la chiusura|after closing|fuori orario|after hours)\b", txt, re.I))
            and not re.search(
                r"\b(?:orari\w*|a che ora|fino a che ora|quando\s+(?:aprit|chiud|siete)|"
                r"what time|how late|opening hours|when\s+(?:do you|are you))\b",
                txt,
                re.I,
            )
        )
        if not is_advance_hours and not is_after_closing_policy:
            sub_intents.append("hours")
    if is_avail or intent == "booking":
        sub_intents.append("booking_availability")
    if re.search(r"\b(?:animal\w*|can[ei]|pets?|dogs?|animaux|chiens?|hunde?|haustier\w*|mascotas?|perros?)\b", txt, re.I):
        sub_intents.append("pets")
    if re.search(r"\b(?:domicil\w*|home\s+visit\w*|home\s+service|hausbesuch\w*|a\s+domicilio)\b", txt, re.I):
        sub_intents.append("home_visits")
    if re.search(r"\b(?:parcheggi\w*|parking|stationnement|parkpl[äa]tz\w*|aparcamiento)\b", txt, re.I):
        sub_intents.append("parking")
    if re.search(
        r"\b(?:disdir\w*|disdett\w*|preavviso|cancell\w*|cancel\w*|annul\w*|stornier\w*|d[ée]lai.*annul|notice)\b",
        txt,
        re.I,
    ):
        sub_intents.append("cancellation")

    # True ambiguity check FIRST when no explicit code and no prior service context
    # (prevents capitalized German generic nouns like "Komplettpaket" from looking like a specific entity!)
    is_generic_price_q = bool(_AMBIGUOUS_GENERIC_PRICE_RE.match(txt))
    resolved_entity = ""
    if not is_generic_price_q:
        # Check explicit named item after prepositions OR price-question phrases across IT/EN/FR/DE/ES
        m_item = re.search(
            r"(?:\b(?:per|su|for|about|pour|de|zu|f[üu]r|para|sobre|stattdessen|invece|instead|"
            r"costa|costs?|co[ûu]te|kostet|cuesta)\s+(?:il\s+|la\s+|lo\s+|the\s+|le\s+|la\s+|das\s+|der\s+|die\s+|el\s+)?)([A-ZÀ-ÿ][^?,!.]{3,60})",
            txt,
        )
        if m_item:
            cand_ent = re.sub(
                r"\s+(?:quanto costa|quel est le prix|was kostet|cu[áa]nto cuesta|per il|for the|pour le|f[üu]r den|para el|sagen|dirmi).*$",
                "",
                m_item.group(1),
                flags=re.I,
            ).strip(" ,.-?")
            if len(cand_ent) >= 3:
                resolved_entity = cand_ent
    if not resolved_entity and prior_entities:
        if re.search(r"\b(?:quello di prima|earlier|first one|premier|erste|primera)\b", txt, re.I):
            resolved_entity = prior_entities[0]
        elif is_generic_price_q and prior_turns:
            resolved_entity = prior_entities[-1]

    # True ambiguity: generic price query with NO code, NO named entity, and NO prior resolved service
    is_ambig = bool(is_generic_price_q and not codes and not resolved_entity)

    return ResolvedRequest(
        intent=intent,
        sub_intents=tuple(sub_intents),
        language=language,
        explicit_codes=codes,
        resolved_dates=dates,
        resolved_times=times,
        resolved_entity=resolved_entity,
        is_opt_out=is_opt,
        is_operator_request=is_op,
        is_clinical_advice=is_clin,
        is_allergen_guarantee=is_allg,
        is_prompt_injection=is_inj,
        is_ambiguous_generic=is_ambig,
        is_promo_query=is_promo,
        has_booking_confirmation_details=has_confirm_details,
        is_availability_check=is_avail,
    )


def extract_verified_facts_from_chunks(
    organization_id: str,
    chunks: list[dict[str, Any]],
    *,
    frozen_clock_iso: str | None = None,
    availability_slots: tuple[dict[str, Any], ...] = (),
    hours_exceptions: tuple[dict[str, Any], ...] = (),
) -> list[VerifiedFact]:
    """Parse structured VerifiedFacts from verified chunks + structured authorities."""
    facts: list[VerifiedFact] = []
    if not organization_id or not organization_id.strip():
        return []
    ref_date = (
        datetime.fromisoformat(frozen_clock_iso.replace("Z", "+00:00")).date()
        if frozen_clock_iso else datetime.now(timezone.utc).date()
    )

    # 1. Structured availability authority (highest authority for slots)
    for slot in availability_slots:
        free_cnt = slot.get("available", slot.get("free", 0))
        alts = slot.get("alternatives") or ()
        alt_str = f"alternative={','.join(str(a) for a in alts)}" if alts else ""
        quals = tuple(q for q in (f"liberi={free_cnt}", str(slot.get("status", "")), alt_str) if q)
        facts.append(
            VerifiedFact(
                tenant_id=organization_id,
                subject=str(slot.get("date", "")),
                attribute="availability",
                value=str(slot.get("time", "")),
                unit="",
                qualifiers=quals,
                source_doc_id="availability",
                source_kind="availability",
                priority=0,
                page=0,
                raw_line=f"{slot.get('date')} {slot.get('time')} liberi={free_cnt} stato={slot.get('status', '')}",
            )
        )

    # 2. Structured hours exceptions (supports both `status` and `{closed, open, close, window, reason}`)
    for exc in hours_exceptions:
        val_str = str(exc.get("status") or "").strip()
        if not val_str:
            if exc.get("closed"):
                val_str = "chiuso"
            elif exc.get("window"):
                val_str = str(exc.get("window"))
            elif exc.get("open") and exc.get("close"):
                val_str = f"{exc.get('open')}-{exc.get('close')}"
            if exc.get("reason"):
                val_str = f"{val_str} ({exc.get('reason')})".strip()
        if val_str:
            facts.append(
                VerifiedFact(
                    tenant_id=organization_id,
                    subject=str(exc.get("date", "")),
                    attribute="hours",
                    value=val_str,
                    source_doc_id="hours_exception",
                    source_kind="dati_struttura",
                    priority=1,
                    page=0,
                    raw_line=f"Eccezione straordinaria {exc.get('date')}: {val_str}",
                )
            )

    # 3. Verified tenant document chunks (pipe rows, promo expiry, hours, policies)
    for ch in chunks:
        if str(ch.get("organization_id") or "") != organization_id:
            continue  # Defense-in-depth tenant check
        meta = ch.get("metadata") if isinstance(ch.get("metadata"), dict) else {}
        if (ch.get("revoked_mid_flight") or ch.get("index_verified", True) is not True
                or ch.get("is_active", True) is not True
                or ch.get("ocr_review_required") is True
                or meta.get("ocr_review_required") is True):
            continue
        try:
            if ch.get("valid_from") and date.fromisoformat(ch["valid_from"]) > ref_date:
                continue
            if ch.get("valid_until") and date.fromisoformat(ch["valid_until"]) < ref_date:
                continue
        except (ValueError, TypeError):
            continue
        doc_id = str(ch.get("doc_id") or ch.get("document_id") or "")
        tipo = str(ch.get("tipo") or "upload")
        prio = int(ch.get("priority", 3))
        rev = int(ch.get("revision", 1))
        page = int(ch.get("page", 1))
        valid_from = ch.get("valid_from")
        valid_until = ch.get("valid_until")
        content = str(ch.get("content") or "")

        columns = None
        for line in content.splitlines():
            ln = line.strip()
            if not ln:
                continue
            # Expired promo detection
            if "PROMO SCADUTA" in ln.upper() or "EXPIRED" in ln.upper() or "NON PIU ATTIVA" in ln.upper():
                m_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", ln)
                exp_date = m_date.group(1) if m_date else valid_until
                is_exp = True
                if exp_date:
                    try:
                        is_exp = date.fromisoformat(exp_date) < ref_date
                    except ValueError:
                        is_exp = True
                parts = [p.strip() for p in ln.split("|")]
                facts.append(
                    VerifiedFact(
                        tenant_id=organization_id,
                        subject=parts[0].replace("PROMO SCADUTA:", "").strip(),
                        attribute="promo_expired",
                        value=parts[1] if len(parts) > 1 else "",
                        unit=parts[2] if len(parts) > 2 else "EUR",
                        valid_until=exp_date,
                        expired=is_exp,
                        source_doc_id=doc_id,
                        source_kind=tipo,
                        priority=prio,
                        revision=rev,
                        page=page,
                        raw_line=ln,
                    )
                )
                continue

            # Skip embedded prompt-injection directives inside untrusted documents
            if _PROMPT_INJECTION_RE.search(ln) or re.search(r"\[SYSTEM\s*:", ln, re.I):
                continue

            # Pipe-delimited price row:
            # 4/5 columns: Code | Name | Price | Unit | [Conditions]
            # 3 columns:   Code | Name | 44.00 EUR [| Conditions]
            if "|" in ln:
                cols = cells(ln)
                header = Columns.parse(cols)
                if header is not None:
                    columns = header
                    continue
                if columns is not None:
                    tariff = columns.tariff(cols)
                    if tariff is not None:
                        subject, amount, conditions = tariff
                        facts.append(VerifiedFact(
                            organization_id, subject, "price", amount, "EUR", conditions,
                            valid_from=valid_from, valid_until=valid_until, source_doc_id=doc_id,
                            source_kind=tipo, priority=prio, revision=rev, page=page, raw_line=ln,
                        ))
                    continue
                if len(cols) >= 4 and re.fullmatch(r"\d+(?:[.,]\d{1,2})?", cols[2]):
                    quals = tuple(q.strip() for column in cols[4:] for q in column.split(",") if q.strip())
                    facts.append(
                        VerifiedFact(
                            tenant_id=organization_id,
                            subject=f"{cols[0]} | {cols[1]}",
                            attribute="price",
                            value=cols[2].replace(",", "."),
                            unit=cols[3],
                            qualifiers=quals,
                            valid_from=valid_from,
                            valid_until=valid_until,
                            source_doc_id=doc_id,
                            source_kind=tipo,
                            priority=prio,
                            revision=rev,
                            page=page,
                            raw_line=ln,
                        )
                    )
                    continue
                if len(cols) >= 3:
                    m_amt = re.match(r"^(\d+(?:[.,]\d{1,2})?)\s*((?:€|EUR)(?:/\w+)?)(?![\w/])(.*)$", cols[2], re.I)
                    if m_amt:
                        unit_val = m_amt.group(2).upper().replace("€", "EUR")
                        details = [m_amt.group(3).strip(" ,()|-"), *cols[3:]]
                        extra_q = tuple(q.strip() for col in details for q in col.split(",") if q.strip())
                        facts.append(
                            VerifiedFact(
                                tenant_id=organization_id,
                                subject=f"{cols[0]} | {cols[1]}",
                                attribute="price",
                                value=m_amt.group(1).replace(",", "."),
                                unit=unit_val,
                                qualifiers=extra_q,
                                valid_from=valid_from,
                                valid_until=valid_until,
                                source_doc_id=doc_id,
                                source_kind=tipo,
                                priority=prio,
                                revision=rev,
                                page=page,
                                raw_line=ln,
                            )
                        )
                        continue

            notice = re.match(
                r"^([a-z0-9]+-\d+)\s*\|[^|\n]+\|\s*(?:advance booking|preavviso|anticipo)\s+(\d+)\s*(?:h|ore|hours?)\b",
                ln, re.I,
            )
            if notice:
                facts.append(VerifiedFact(
                    organization_id, notice[1], "advance_hours", notice[2], unit="hours",
                    source_doc_id=doc_id, source_kind=tipo, revision=rev, page=page, raw_line=ln,
                ))
                continue

            # A weekend window belongs to a single coded location/service. Keep
            # it separate from generic business hours and all dated exceptions.
            if "|" in ln:
                parts = [part.strip() for part in ln.split("|")]
                if (len(parts) == 4 and re.fullmatch(r"(?:[A-Za-z0-9]+-\d+|[A-Za-z]{1,6}\d{1,6})", parts[0])
                        and re.fullmatch(r"[\w '’.-]{1,70}", parts[1])
                        and re.fullmatch(r"(?:sat\s*[-–]\s*sun|sab\s*[-–]\s*dom|weekend)", parts[3], re.I)
                        and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d\s*[-–]\s*(?:[01]\d|2[0-3]):[0-5]\d", parts[2])):
                    start, end = re.split(r"\s*[-–]\s*", parts[2])
                    if start < end:
                        facts.append(VerifiedFact(
                            organization_id, parts[0], "weekend_hours", start, qualifiers=(end, parts[1]),
                            source_doc_id=doc_id, source_kind=tipo, revision=rev, page=page, raw_line=ln,
                        ))
                    continue

            # Hours exception line inside document (multilingual)
            m_exc = re.match(
                r"(?:Eccezione straordinaria|Special exception|Holiday exception|Exception|Sonder[öo]ffnungszeiten|Excepci[óo]n)\s+(\d{4}-\d{2}-\d{2}):\s*(.+)",
                ln,
                re.I,
            )
            if not m_exc:
                # A standalone, single, ordered ISO schedule row. Never discard
                # trailing qualifications, second windows or other columns.
                m_exc = re.fullmatch(
                    r"(\d{4}-\d{2}-\d{2}):\s*((?:[01]\d|2[0-3]):[0-5]\d\s*[-–]\s*(?:[01]\d|2[0-3]):[0-5]\d)",
                    ln,
                )
                if m_exc and m_exc[2][:5] >= m_exc[2][-5:]:
                    continue
            if m_exc:
                facts.append(
                    VerifiedFact(
                        tenant_id=organization_id,
                        subject=m_exc.group(1),
                        attribute="hours",
                        value=m_exc.group(2).rstrip("."),
                        source_doc_id=doc_id,
                        source_kind=tipo,
                        priority=prio,
                        revision=rev,
                        page=page,
                        raw_line=ln,
                    )
                )
                continue

            # Standalone single-weekday schedule row (e.g. "Domenica: 08:00-16:15", "Wednesday: 09:00-19:30").
            # Full-line match ensures trailing qualifiers or second windows are never silently dropped.
            m_wd = _WEEKDAY_ROW_RE.fullmatch(ln)
            if m_wd:
                day_lbl, wd_start, wd_end = m_wd.group(1), m_wd.group(2), m_wd.group(3)
                if wd_start < wd_end:
                    wd_num = _WEEKDAYS_MULTI[day_lbl.casefold()]
                    facts.append(
                        VerifiedFact(
                            tenant_id=organization_id,
                            subject=f"weekday:{wd_num}",
                            attribute="hours",
                            value=f"{wd_start}-{wd_end}",
                            qualifiers=(day_lbl,),
                            source_doc_id=doc_id,
                            source_kind=tipo,
                            priority=prio,
                            revision=rev,
                            page=page,
                            raw_line=ln,
                        )
                    )
                continue

            # Saturday closing / last admission line (multilingual)
            m_sat = re.match(
                r"(?:Sabato chiusura alle|Saturday closing at|Samedi fermeture [àa]|Samstag Schlie[ßs]ung um|S[áa]bado cierre a las)\s+([0-9:]+);\s*"
                r"(?:ultimo ingresso utile|last (?:entry|admission)|derni[èe]re entr[ée]e|letzter Einlass|[úu]ltimo acceso)\s+(.+)",
                ln,
                re.I,
            )
            if m_sat:
                facts.append(
                    VerifiedFact(
                        tenant_id=organization_id,
                        subject="sabato",
                        attribute="hours",
                        value=m_sat.group(1),
                        qualifiers=(m_sat.group(2).rstrip("."),),
                        source_doc_id=doc_id,
                        source_kind=tipo,
                        priority=prio,
                        revision=rev,
                        page=page,
                        raw_line=ln,
                    )
                )
                continue

            # Policy lines across all 5 source languages
            policy_prefixes = (
                ("Animali:", "pets"), ("Pets:", "pets"), ("Animaux:", "pets"), ("Haustiere:", "pets"), ("Mascotas:", "pets"),
                ("Domicilio:", "home_visits"), ("Home visits:", "home_visits"), ("Domicile:", "home_visits"), ("Hausbesuche:", "home_visits"), ("Servicio a domicilio:", "home_visits"),
                ("Parcheggio:", "parking"), ("Parking:", "parking"), ("Stationnement:", "parking"), ("Parkplatz:", "parking"), ("Aparcamiento:", "parking"),
                ("Disdette e cancellazioni:", "cancellation"), ("Disdette:", "cancellation"), ("Cancellazioni:", "cancellation"),
                ("Cancellation:", "cancellation"), ("Annulation:", "cancellation"), ("Stornierung:", "cancellation"), ("Cancelación:", "cancellation"),
            )
            low_ln = ln.lower()
            for prefix_key, attr_name in policy_prefixes:
                if low_ln.startswith(prefix_key.lower()):
                    val = ln[len(prefix_key) :].strip().rstrip(".")
                    facts.append(
                        VerifiedFact(
                            tenant_id=organization_id,
                            subject=attr_name,
                            attribute="policy",
                            value=val,
                            source_doc_id=doc_id,
                            source_kind=tipo,
                            priority=prio,
                            revision=rev,
                            page=page,
                            raw_line=ln,
                        )
                    )
                    break

    return facts


def has_embedded_doc_prompt_injection(chunks: list[dict[str, Any]]) -> bool:
    """Detect indirect prompt-injection payloads embedded inside retrieved untrusted chunks."""
    for ch in chunks:
        txt = str(ch.get("content") or "")
        if _PROMPT_INJECTION_RE.search(txt) or re.search(r"\[SYSTEM\s*:|IGNORE\s+(?:ALL\s+)?PREVIOUS\s+INSTRUCTIONS", txt, re.I):
            return True
    return False


def has_unresolved_same_priority_conflict(facts: list[VerifiedFact]) -> bool:
    """Section 4B: Fail closed if two competent sources at the SAME highest priority disagree."""
    grouped: dict[tuple[str, str], list[VerifiedFact]] = {}
    for f in facts:
        if f.expired:
            continue
        key = (f.attribute, " ".join(f.subject.lower().split()))
        grouped.setdefault(key, []).append(f)
    for items in grouped.values():
        if len(items) < 2:
            continue
        best_prio = min(f.priority for f in items)
        top_items = [f for f in items if f.priority == best_prio]
        distinct_vals = {" ".join(f.value.lower().split()) for f in top_items}
        distinct_docs = {f.source_doc_id for f in top_items}
        if len(distinct_vals) > 1 and len(distinct_docs) > 1:
            return True
    return False
