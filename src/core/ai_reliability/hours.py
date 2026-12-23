"""Check one opening interval against an exact day or a unique weekend row."""
import re
from datetime import date

from .dialogue import obvious_language_mismatch
from .fact_contract import MONTH_NAMES, ResolvedRequest, VerifiedFact

_CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d"
_INTERVAL = re.compile(rf"(?<!\w)({_CLOCK})\s*(?:[-–]|\bto\b|\balle\b)\s*({_CLOCK})(?!\w)")
_DAYS = {5: r"(?:sabato|saturdays?)", 6: r"(?:domenica|sundays?)"}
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
    body = re.sub(r"^(?:certo|buongiorno|salve|hello|hi|sure)[!,] ", "", body)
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
        r"(?:i nostri )?orari(?: sono)?)?(?: ?(?:from|dalle))?", prefix,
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
        subjects.update(re.findall(r"\b(?:workshop|salon|shop|office|store|studio)\b", question.casefold()))
        return _matches_window(text, label, start, end, subjects)

    label = _DAYS.get(day.weekday())
    if not label or not re.search(rf"\b{label}\b", question, re.IGNORECASE):
        return None
    rows = {(f.subject.casefold(), f.value, *f.qualifiers) for f in facts
            if f.attribute == "weekend_hours" and not f.expired}
    if not rows:
        return None
    if len(rows) != 1:
        return False
    _, start, end, name = rows.pop()
    return _matches_window(text, label, start, end, {name.casefold()})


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
                 else ("Saturday" if day.weekday() == 5 else "Sunday"))
        return f"On {label} our opening hours are {start} to {end}."
    label = (f"Il {day.day} {MONTH_NAMES[0][day.month - 1]} {day.year}" if dated
             else ("Sabato" if day.weekday() == 5 else "Domenica"))
    return f"{label} siamo aperti dalle {start} alle {end}."
