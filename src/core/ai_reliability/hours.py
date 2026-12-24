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
    r"\b(?:spa|club|palestra|officina|salone|negozio|ristorante|clinica|piscina|"
    r"garage|gym|workshop|salon|shop|office|store|studio)\b"
)
_CLOSING_TIME_QUERY_RE = re.compile(
    r"\b(?:how late|what time .* close|when .* close|fino a che ora|"
    r"a che ora (?:chiud\w*|posso entrare|si pu[òo] entrare)|orario di chiusura)\b",
    re.IGNORECASE,
)
_FORBIDDEN_HOURS_RE = re.compile(
    r"\b(?:chius[oiae]|closed|ferm[ée]e?s?|geschlossen|cerrad[oa]s?|"
    r"prenotazion\w*|booking|reserv\w*|confirm\w*|conferm\w*|"
    r"disponibil\w*|availab\w*|solo su)\b",
    re.IGNORECASE,
)
_ALL_WEEKDAYS_RE = re.compile(
    r"\b(?:luned[ìi]|marted[ìi]|mercoled[ìi]|gioved[ìi]|venerd[ìi]|sabato|domenica|"
    r"mondays?|tuesdays?|wednesdays?|thursdays?|fridays?|saturdays?|sundays?)\b",
    re.IGNORECASE,
)
_GREETING_RE = re.compile(r"^(?:s[ìi]|yes|certo|buongiorno|buonasera|salve|ciao|hello|hi|sure)[!,.]\s*")
_TWELVE_HOUR_RE = re.compile(r"(?<!\w)(1[0-2]|0?[1-9]):([0-5]\d)\s*(am|pm)\b", re.IGNORECASE)
_SINGLE_HOUR_RE = re.compile(r"(?<!\d)(\d):([0-5]\d)(?!\d)")
# Only pure social courtesies with no digits or weekday names may trail a verified schedule.
_COURTESY = re.compile(
    r"[.!] (?:grazie|thank you|buona giornata|have a nice day|"
    r"se (?:desider[ia]|vuoi) (?:ulteriori informazioni(?: o )?)?"
    r"(?:prenotare(?: un[a]? (?:visita|sessione|appuntamento))?)?, "
    r"(?:siamo a disposizione|(?:fammi|mi faccia) sapere (?:l['’]orario e la data|la data e l['’]orario))|"
    r"(?:let me know|feel free to) [^.!?\d]{1,80})$"
)
_WINDOW_SKELETON_RE = re.compile(
    r"(?:|"
    r"(?:we(?:'re|'ll be| are| will be)|it(?:'s|'ll be| is| will be)|is|are|will be)? ?open(?: with special hours)?|"
    r"we (?:have|will have) special hours|"
    r"(?:our |the )?(?:special )?(?:opening )?hours(?: are| will be)?|"
    r"(?:siamo|saremo|è|sarà) apert[aeio](?: con orari[oi]? special[ei])?|"
    r"(?:abbiamo|avremo) orari[oi]? special[ei]|"
    r"(?:la )?(?:nostra )?apertura (?:è|sarà)|"
    r"(?:i nostri )?orari(?: speciali| di apertura)?(?: sono| saranno)?|"
    r"(?:l['’]|il nostro )?orario(?: speciale| di apertura)?(?: è| sarà)?)"
)
_CLOSING_SKELETON_RE = re.compile(
    r"(?:(?:we(?:'re|'ll be| are| will be)|it(?:'s|'ll be| is| will be)|is|are|will be)? ?open|"
    r"(?:we |it )?closes?|"
    r"(?:siamo|saremo|è|sarà) apert[aeio]|"
    r"(?:chiude|chiudiamo)|"
    r"(?:pu[òo]i?|si pu[òo]|potete) entrare|"
    r"(?:l['’]ultimo ingresso è|last entry is))"
)


def _normalize_12h_clock(body: str) -> str:
    """Normalize curly apostrophes, 12-hour AM/PM times, and single-digit 24h hours."""
    text = body.replace("\u2019", "'")

    def _to_24h(m: re.Match) -> str:
        hour = int(m.group(1))
        minute = m.group(2)
        mer = m.group(3).lower()
        if mer == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return f"{hour:02d}:{minute}"

    text = _TWELVE_HOUR_RE.sub(_to_24h, text)
    text = _SINGLE_HOUR_RE.sub(lambda m: f"0{m.group(1)}:{m.group(2)}", text)
    return text


def _prepare_body(text: str) -> str | None:
    body = " ".join(_normalize_12h_clock(text.casefold()).split()).rstrip(".!")
    body = _COURTESY.sub("", body).rstrip(".!")
    # Strip pure courtesy trailing sentences (no digits, no weekday names, no forbidden words)
    body = _GREETING_RE.sub("", body)
    if _FORBIDDEN_HOURS_RE.search(body):
        return None
    return body


def _strip_verified_day_and_subject(
    body: str, label: str, subjects: set[str], expected_weekday: int | None = None,
) -> str | None:
    wd_opt = f"(?:{_DAYS[expected_weekday]} )?" if expected_weekday is not None else ""
    day_re = re.compile(rf"\b(?:(?:il|la|del|on|for|per il|per la|per) )?{wd_opt}{label}\b")
    rem, count = day_re.subn(" ", body)
    if count != 1:
        return None
    # Reject any residual weekday names or extra 4-digit years.
    if _ALL_WEEKDAYS_RE.search(rem):
        return None
    if re.search(r"\b(?:19|20)\d{2}\b", rem):
        return None
    rem = " ".join(rem.replace(",", " ").split())
    for name in sorted((s for s in subjects if s), key=len, reverse=True):
        rem, _ = re.subn(
            rf"\b(?:(?:l['’]|il |la |lo |our |the )?(?:(?:nostro|nostra) )?)?{re.escape(name)}\b",
            " ",
            rem,
            count=1,
        )
    rem = " ".join(rem.replace(",", " ").replace(":", " ").split())
    return rem


def _matches_window(
    text: str, label: str, start: str, end: str, subjects: set[str],
    expected_weekday: int | None = None,
) -> bool:
    """Order-independent verification of one opening window; fail-closed on any residual claim."""
    body = _prepare_body(text)
    if body is None:
        return False
    clocks = [c.zfill(5) for c in re.findall(_CLOCK, body)]
    if clocks != [start, end]:
        return False
    win_re = re.compile(
        rf"(?:from |dalle |between |tra le )?{re.escape(start)}"
        rf"(?: ?[-–] ?| to | alle | e le ){re.escape(end)}(?!\w)"
    )
    rem, wcount = win_re.subn(" ", body)
    if wcount != 1:
        return False
    skel = _strip_verified_day_and_subject(rem, label, subjects, expected_weekday=expected_weekday)
    if skel is None:
        return False
    return bool(_WINDOW_SKELETON_RE.fullmatch(skel))


def _matches_closing_time(text: str, label: str, end: str, subjects: set[str]) -> bool:
    """Order-independent verification of a single closing time; fail-closed on any residual claim."""
    body = _prepare_body(text)
    if body is None:
        return False
    clocks = [c.zfill(5) for c in re.findall(_CLOCK, body)]
    if clocks != [end]:
        return False
    time_re = re.compile(rf"(?:until |at |fino alle |alle ){re.escape(end)}(?!\w)")
    rem, tcount = time_re.subn(" ", body)
    if tcount != 1:
        return False
    skel = _strip_verified_day_and_subject(rem, label, subjects, expected_weekday=None)
    if skel is None:
        return False
    return bool(_CLOSING_SKELETON_RE.fullmatch(skel))


def single_day_answer(
    request: ResolvedRequest, question: str, text: str,
    facts: list[VerifiedFact], exceptions: list[VerifiedFact],
    *, org_name: str = "",
) -> bool | None:
    """None delegates other schedules to their existing, separate contracts."""
    if (request.language not in {"it", "en"} or len(request.resolved_dates) != 1
            or request.explicit_codes or "hours" not in request.sub_intents):
        return None
    day = date.fromisoformat(request.resolved_dates[0])
    extra_subjects = {"centro", "attività"}
    extra_subjects.update(_SECTOR_SUBJECTS_RE.findall(question.casefold()))
    if org_name and org_name.strip():
        low_org = org_name.strip().casefold()
        extra_subjects.add(low_org)
        extra_subjects.update(_SECTOR_SUBJECTS_RE.findall(low_org))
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
        return _matches_window(text, label, start, end, extra_subjects, expected_weekday=day.weekday())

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
    if _matches_window(text, label, start, end, extra_subjects):
        return True
    if _CLOSING_TIME_QUERY_RE.search(question):
        return _matches_closing_time(text, label, end, extra_subjects)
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
