"""Check one opening interval against an exact day or a unique weekend row."""
import re
from datetime import date

from .dialogue import obvious_language_mismatch
from .fact_contract import MONTH_NAMES, ResolvedRequest, VerifiedFact

_CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d"
_INTERVAL = re.compile(rf"(?<!\w)({_CLOCK})\s*(?:[-–]|\bto\b|\balle\b)\s*({_CLOCK})(?!\w)")
_DAYS = {
    0: r"(?:luned[ìi]|mondays?)",
    1: r"(?:marted[ìi]|tuesdays?)",
    2: r"(?:mercoled[ìi]|wednesdays?)",
    3: r"(?:gioved[ìi]|thursdays?)",
    4: r"(?:venerd[ìi]|fridays?)",
    5: r"(?:sabato|saturdays?)",
    6: r"(?:domenica|sundays?)",
}
_WEEKDAY_IT = ("Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica")
_WEEKDAY_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_SECTOR_SUBJECTS_RE = re.compile(
    r"\b(?:palestra|officina|salone|negozio|ristorante|clinica|piscina|"
    r"garage|gym|workshop|salon|shop|office|store|studio)\b"
)
_CLOSING_TIME_QUERY_RE = re.compile(
    r"\b(?:how late|what time .* close|when .* close|fino a che ora|a che ora chiud\w*|orario di chiusura)\b",
    re.IGNORECASE,
)
# Only social courtesies or a request for details may follow a verified
# interval. An offer, qualification, second interval or confirmation cannot.
_COURTESY = re.compile(
    r"[.!] (?:grazie|thank you|buona giornata|have a nice day|"
    r"se (?:desider[ia]|vuoi) (?:ulteriori informazioni(?: o )?)?"
    r"(?:prenotare(?: un[a]? (?:visita|sessione|appuntamento))?)?, "
    r"(?:siamo a disposizione|(?:fammi|mi faccia) sapere (?:l['’]orario e la data|la data e l['’]orario)))$"
)


def _matches_window(text: str, label: str, start: str, end: str, subjects: set[str]) -> bool:
    """Bind the time pair, day and optional subject; reject residual claims."""
    body = " ".join(text.casefold().split()).rstrip(".!")
    body = _COURTESY.sub("", body)
    body = re.sub(r"^(?:s[ìi]|yes|certo|buongiorno|salve|hello|hi|sure)[!,] ", "", body)
    window = _INTERVAL.search(body)
    if not window or window.end() != len(body):
        return False
    if tuple(t.zfill(5) for t in window.groups()) != (start, end):
        return False
    prefix = body[:window.start()].rstrip(" ,:")
    day = re.compile(rf"\b(?:(?:il|la|del|on) )?{label}\b")
    prefix, count = day.subn(" ", prefix)
    if count != 1:
        return False
    prefix = " ".join(prefix.replace(",", " ").split())
    # Remove only verified subject names, never arbitrary noun phrases.
    for name in sorted(subjects, key=len, reverse=True):
        prefix, n = re.subn(
            rf"^(?:(?:il|la|our|the) )?(?:(?:nostro|nostra) )?{re.escape(name)}\b", "", prefix,
        )
        if n:
            break
    prefix = " ".join(prefix.strip(" :").split())
    return bool(re.fullmatch(
        r"(?:(?:we(?:'re| are| will be)|is|are|will be) open|open|"
        r"(?:our )?(?:opening )?hours(?: are)?|"
        r"(?:siamo|saremo|è|sarà) apert[aeio]|(?:la )?(?:nostra )?apertura (?:è|sarà)|"
        r"(?:i nostri )?orari(?: sono)?)"
        r"(?: con orari[oi]? special[ei]:?| with special hours:?)?"
        r"(?: ?(?:from|dalle))?", prefix,
    ))


def _matches_closing_time(text: str, label: str, end: str, subjects: set[str]) -> bool:
    """Bind a single closing time, day and optional subject; reject residual claims."""
    body = " ".join(text.casefold().split()).rstrip(".!")
    body = _COURTESY.sub("", body)
    body = re.sub(r"^(?:s[ìi]|yes|certo|buongiorno|salve|hello|hi|sure)[!,] ", "", body)
    time_m = re.search(rf"(?<!\w)({_CLOCK})(?!\w)", body)
    if not time_m or time_m.end() != len(body):
        return False
    if time_m.group(1).zfill(5) != end:
        return False
    prefix = body[:time_m.start()].rstrip(" ,:")
    day = re.compile(rf"\b(?:(?:il|la|del|on) )?{label}\b")
    prefix, count = day.subn(" ", prefix)
    if count != 1:
        return False
    prefix = " ".join(prefix.replace(",", " ").split())
    for name in sorted(subjects, key=len, reverse=True):
        prefix, n = re.subn(
            rf"^(?:(?:il|la|our|the) )?(?:(?:nostro|nostra) )?{re.escape(name)}\b", "", prefix,
        )
        if n:
            break
    prefix = " ".join(prefix.strip(" :").split())
    return bool(re.fullmatch(
        r"(?:(?:we(?:'re| are| will be)|is|are|will be) )?open until|"
        r"(?:we |it )?closes? at|"
        r"(?:(?:siamo|saremo|è|sarà) )?apert[aeio] fino alle|"
        r"(?:chiude|chiudiamo) alle",
        prefix,
    ))


def single_day_answer(
    request: ResolvedRequest, question: str, text: str,
    facts: list[VerifiedFact], exceptions: list[VerifiedFact],
) -> bool | None:
    """None delegates other schedules to their existing, separate contracts."""
    if (request.language not in {"it", "en"} or len(request.resolved_dates) != 1
            or request.explicit_codes or "hours" not in request.sub_intents):
        return None
    day = date.fromisoformat(request.resolved_dates[0])
    if exceptions:
        windows = {f.value for f in exceptions}
        if len(windows) != 1:
            return False
        match = _INTERVAL.fullmatch(windows.pop())
        if not match:
            return None
        start, end = (t.zfill(5) for t in match.groups())
        if start >= end:
            return False
        it, en = (MONTH_NAMES[i][day.month - 1] for i in (0, 2))
        label = (rf"(?:{day.isoformat()}|(?:0?{day.day} (?:{it}|{en})|"
                 rf"{en} 0?{day.day}(?:st|nd|rd|th)?)(?:,? {day.year})?)")
        # Allow a named occasion echoed from the request only as an
        # adjunct to the exact verified date, never to infer a window.
        occasion = re.search(
            r"\bper (?:la |il |l['’])?([A-ZÀ-Ü][a-zà-ÿ]{2,30})[?!. ]*$", question,
        )
        if occasion:
            label += (r"(?:,? per (?:la festività (?:del |della |dell['’]|di ))?"
                      rf"(?:il |la |l['’])?{re.escape(occasion[1].casefold())})?")
        subjects = {"centro", "attività"}
        subjects.update(_SECTOR_SUBJECTS_RE.findall(question.casefold()))
        return _matches_window(text, label, start, end, subjects)

    label = _DAYS.get(day.weekday())
    if not label or not re.search(rf"\b{label}\b", question, re.IGNORECASE):
        return None
    rows = {(f.subject.casefold(), f.value, *f.qualifiers) for f in facts
            if f.attribute == "weekend_hours" and not f.expired}
    if rows:
        if len(rows) != 1:
            return False
        _, start, end, name = rows.pop()
        return _matches_window(text, label, start, end, {name.casefold()})

    weekday_facts = [
        f for f in facts
        if f.attribute == "hours" and not f.expired and f.subject == f"weekday:{day.weekday()}"
    ]
    if not weekday_facts:
        return None
    windows: set[tuple[str, str]] = set()
    for f in weekday_facts:
        match = _INTERVAL.fullmatch(f.value)
        if not match:
            return False
        s, e = (t.zfill(5) for t in match.groups())
        if s >= e:
            return False
        windows.add((s, e))
    if len(windows) != 1:
        return False
    start, end = windows.pop()
    subjects = {"centro", "attività"}
    subjects.update(_SECTOR_SUBJECTS_RE.findall(question.casefold()))
    if _matches_window(text, label, start, end, subjects):
        return True
    if _CLOSING_TIME_QUERY_RE.search(question):
        return _matches_closing_time(text, label, end, subjects)
    return False


def localize_verified_day(request: ResolvedRequest, text: str, *, dated: bool) -> str | None:
    """Render a verified single interval in the language of a pure hours query."""
    if request.sub_intents != ("hours",) or not obvious_language_mismatch(text, request.language):
        return None
    day = date.fromisoformat(request.resolved_dates[0])
    window = _INTERVAL.search(text.casefold())
    if not window:
        return None
    start, end = window.groups()
    if request.language == "en":
        label = (f"{MONTH_NAMES[2][day.month - 1]} {day.day}, {day.year}" if dated
                 else _WEEKDAY_EN[day.weekday()])
        return f"On {label} our opening hours are {start} to {end}."
    label = (f"Il {day.day} {MONTH_NAMES[0][day.month - 1]} {day.year}" if dated
             else _WEEKDAY_IT[day.weekday()])
    return f"{label} siamo aperti dalle {start} alle {end}."
