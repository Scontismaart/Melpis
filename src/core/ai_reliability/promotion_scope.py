"""Preserve promotion headings during publication and exclude stale terms before prompting."""

import re
from datetime import date
from zoneinfo import ZoneInfo

from src.core.ai_reliability.fact_contract import (
    MONTH_NAMES,
    extract_verified_facts_from_chunks,
)

_PROMO = re.compile(
    r"\b(?:promo(?:tion[s]?|zione|zioni|ci[oó]n)?|offert[ae]|offers?|deals?|sale|scont[oi]|discounts?|"
    r"offres?|ofertas?|aktion|angebot[e]?)\b",
    re.IGNORECASE,
)
_REGULAR = re.compile(
    r"^(?:listino (?:ordinario|standard|base)|prezzi (?:ordinari|normali|standard)|"
    r"(?:regular|standard|normal) prices?(?: list)?|tarifs normaux|precios normales|normalpreise)\s*[:.]?$",
    re.IGNORECASE,
)
_UNTIL = re.compile(
    r"\b(?:fino (?:a|al)|scadenz[ae]|scade|valid[ao] (?:al|sino al)|until|through|ends?|expires?|expiry|"
    r"jusqu.au|hasta|bis)\b",
    re.IGNORECASE,
)
_FROM = re.compile(r"\b(?:dal|from|du|desde|ab)\b", re.IGNORECASE)
_EXPIRED = re.compile(
    r"\b(?:expired|scadut[aeio]|non pi[uù] attiv[aeio]|expir[ée]es?|abgelaufen|caducad[ao])\b",
    re.IGNORECASE,
)
_MONTH = {name: n for names in MONTH_NAMES for n, name in enumerate(names, 1)}
_MONTHS = "|".join(_MONTH)
_DATE = re.compile(
    rf"\b(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}[./]\d{{1,2}}[./]\d{{4}}|"
    rf"\d{{1,2}}\.? (?:de )?(?:{_MONTHS}) (?:de )?\d{{4}}|(?:{_MONTHS}) \d{{1,2}},? \d{{4}})\b",
    re.IGNORECASE,
)


def sections(text):
    """Split only at explicit commercial section boundaries. Never infer expiry from a bare amount."""
    header = ""
    lines = []
    for raw in text.splitlines():
        line = raw.strip().strip("#* ").strip()
        # A Markdown title cell with surrounding delimiters is still a heading.
        if line.startswith("|") and line.endswith("|"):
            line = line.strip("| ").strip()
        regular = _REGULAR.fullmatch(line)
        temporal = _UNTIL.search(line) or _EXPIRED.search(line)
        if len(header) > 500:
            raise ValueError("chunk_limit")
        heading = "|" not in line and (
            (
                _PROMO.search(line)
                and (temporal or _DATE.search(line) or _PROMO.match(line))
            )
            or (
                temporal
                and (
                    header
                    or re.search(
                        r"\b(?:valid\w*|scadenz[ae]|expires?|expiry)\b",
                        line,
                        re.IGNORECASE,
                    )
                )
            )
        )
        if heading or (header and regular):
            if header and not any(lines) and heading and not _PROMO.search(line):
                header += "\n" + line
                continue
            if lines or header:
                yield header, "\n".join(lines)
            header, lines = (line, []) if heading else ("", [raw])
        elif line or lines:
            lines.append(raw)
    if lines or header:
        yield header, "\n".join(lines)


def _date(value):
    if "-" in value:
        return date.fromisoformat(value)
    fields = re.split(r"[./ ]+", value.lower().replace(" de ", " ").replace(",", ""))
    day, month, year = fields
    if day in _MONTH:
        day, month = month, day
    return date(int(year), _MONTH[month] if month in _MONTH else int(month), int(day))


def _current(terms, today):
    if _EXPIRED.search(terms):
        return False
    try:
        dates = [_date(item) for item in _DATE.findall(terms)]
    except ValueError:
        return False
    if len(dates) == 2:
        return dates[0] <= today <= dates[1]
    if len(dates) == 1 and _UNTIL.search(terms) and not _FROM.search(terms):
        return today <= dates[0]
    # No automatic renewal for offers without a verifiable interval.
    return False


def current_evidence(rows, request, question, *, now, timezone_name):
    """Input is already tenant-checked. Keep prompt and validator on the same filtered rows."""
    today = now.astimezone(ZoneInfo(timezone_name)).date()
    kept = []
    removed = False
    active_offers = []
    for row in rows:
        text = str(row.get("content") or "")
        if not (_PROMO.search(text) or _UNTIL.search(text) or _EXPIRED.search(text)):
            kept.append(row)
            continue
        parts = []
        for heading, body in sections(text):
            if heading and not _current(heading, today):
                removed = True
                continue
            lines = [heading] if heading else []
            for line in body.splitlines():
                if _EXPIRED.search(line) or (
                    "|" in line
                    and (
                        _PROMO.search(line)
                        or (_UNTIL.search(line) and _DATE.search(line))
                    )
                    and not _current(line, today)
                ):
                    removed = True
                    continue
                lines.append(line)
            if heading and len(lines) > 1:
                active_offers.append("\n".join(lines))
            parts.extend(lines)
        if parts:
            kept.append(dict(row, content="\n".join(parts)))
    if not removed or not kept:
        return kept
    if request.is_promo_query and (
        not active_offers
        or any(
            not any(
                re.search(
                    r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", offer, re.IGNORECASE
                )
                for offer in active_offers
            )
            for code in request.explicit_codes
        )
    ):
        return []
    if "price" in request.sub_intents and not request.is_ambiguous_generic:
        # Never substitute a different product after dropping the only matching offer.
        facts = extract_verified_facts_from_chunks(
            str(kept[0]["organization_id"]),
            kept,
            frozen_clock_iso=now.isoformat(),
        )
        if not any(
            fact.attribute == "price"
            and not fact.expired
            and any(
                name.strip()
                and re.search(
                    r"(?<![\w-])" + re.escape(name.strip()) + r"(?![\w-])",
                    question,
                    re.IGNORECASE,
                )
                for name in fact.subject.split("|")
            )
            for fact in facts
        ):
            return []
    return kept
