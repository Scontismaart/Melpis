"""Read-only, tenant-scoped restaurant table enquiries. No booking or model tools."""
from __future__ import annotations

import re

from src.core.ai_reliability import runtime
from src.core.ai_reliability.fact_contract import resolve_dates_tz_aware
from src.core.bookings.auto_policy import (
    AutoBookingRequest,
    parse_and_validate_auto_booking,
    validate_auto_booking_configuration,
)
from src.core.bookings.service import STATI_LIBERI

_TABLE = re.compile(r"\b(?:table|tavolo)\b", re.I)
_AVAILABLE = re.compile(r"\b(?:available|availability|free|disponibil[eiàa]|disponibilit[àa]|libero)\b", re.I)
_QUESTION = re.compile(
    r"(?:(?:hi|hello|salve|ciao|buongiorno|buonasera)[,!]?\s*)?"
    r"(?P<ask>is (?:there )?a table(?: available| free)?|do you have (?:an available |a free |a )table|"
    r"avete un tavolo(?: disponibile| libero)?|(?:c'è|c’è|è disponibile) un tavolo(?: disponibile| libero)?)\b"
)
_FIELD = re.compile(
    r"(?:(?:on |il )?(?P<day>\d{4}-\d{2}-\d{2}|oggi|domani|today|tomorrow)|"
    r"(?:alle |at )?(?P<hour>\d{1,2}:\d{2})|"
    r"(?:for |per )(?P<count>[1-9]\d?)(?: people| guests| persone| coperti)?)\b"
)


def table_enquiry(text: str) -> bool:
    return bool(_TABLE.search(text) and _AVAILABLE.search(text))


async def table_reply(text, org_id, organizations, service):
    """Return a snapshot for a plain question, clarify missing details or defer to staff."""
    query = " ".join(text.casefold().split()).rstrip("?.!")
    question = _QUESTION.match(query)
    if not question:
        return None
    english = question["ask"].startswith(("is ", "do "))
    remaining = query[question.end():].strip(" ,")
    values = {}
    while remaining:
        field = _FIELD.match(remaining)
        if not field or field.lastgroup in values:
            return None
        values[field.lastgroup] = field[field.lastgroup]
        remaining = remaining[field.end():].strip(" ,")

    profile = await runtime._read_profile(organizations, org_id)
    if profile.get("verticale") != "ristorante":
        return None
    if len(values) < 3:
        return ("Please send the date, time and number of guests together so I can check the table."
                if english else "Per verificare il tavolo, scrivimi insieme data, ora e numero di persone.")

    org = await organizations.get_organization(org_id)
    if not org or str(org["id"]) != str(org_id) or not org.get("timezone"):
        return None
    now = runtime.utc_now()
    dates = resolve_dates_tz_aware(values["day"], now.isoformat(), org["timezone"])
    if len(dates) != 1:
        return None
    hour = values["hour"].zfill(5)
    size = int(values["count"])
    settings = await service.repo.get_booking_settings(org_id)
    if not settings or str(settings.get("organization_id")) != str(org_id):
        return None
    if not validate_auto_booking_configuration(settings, org["timezone"], "ristorante").valid:
        return None
    # A published resource catalog can impose constraints beyond the hourly
    # seat count. Its staff observation API cannot be called as a customer.
    if "catalog_v2" in settings["config"]:
        return None
    request = AutoBookingRequest("ristorante/tavolo", dates[0], hour, size)
    slot = parse_and_validate_auto_booking(settings, org["timezone"], request, now=now).booking
    if not slot or slot.authority not in {"internal", "internal_calendar_sync"}:
        return None

    # Never use the legacy fallback capacity of 40 or read individual bookings.
    hourly = await service.repo.booking_capacity_by_hour(org_id, slot.date, STATI_LIBERI)
    occupied = hourly.get(slot.time.hour, 0)
    if type(occupied) is not int or occupied < 0:
        return None
    if (await service.repo.get_booking_settings(org_id) != settings
            or await runtime._read_business(organizations, org_id) != (profile, org["timezone"])):
        return None
    available = slot.capacity - occupied >= size
    if english:
        status = "available" if available else "unavailable"
        return (f"Seating for {size} on {slot.date} at {hour} is currently {status}. "
                "No reservation has been made.")
    status = "è disponibile" if available else "non è disponibile"
    return (f"Al momento il tavolo per {size} del {slot.date} alle {hour} {status}. "
            "Nessuna prenotazione è stata effettuata.")
