"""Italian and English answers evaluated at the worker evidence boundary."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.core.ai_reliability import runtime
from src.core.guardrails.validator import EsitoValidazione


ORG = "710bc44f-1e62-4926-946c-c44277c73813"


async def prepare(monkeypatch, question, *lines):
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "1")
    monkeypatch.setattr(runtime, "utc_now", lambda: datetime(2027, 1, 1, 23, 30, tzinfo=timezone.utc))
    repo = SimpleNamespace(get_organization=AsyncMock(return_value={
        "id": ORG, "business_profile": {"orari": "Mon-Fri 08:00-17:00"}, "timezone": "Europe/London",
    }))
    chunks = [dict(organization_id=ORG, document_id="doc", is_active=True, revision=2,
                   stato="indicizzata", content=line, tipo="upload") for line in lines]
    ctx = SimpleNamespace(chunks=chunks, knowledge_epoch=4)
    return await runtime.prepare(ctx, repo, ORG, question)


@pytest.mark.asyncio
@pytest.mark.parametrize("question,answer", [
    ("What are the weekend hours for GL-23?", "Our Green Lounge (GL‑23) is open on weekends from 09:00 to 18:30."),
    ("Che orari fa GL-23 nel weekend?", "Salve! La fascia oraria del Green Lounge (GL-23) nel weekend è dalle 09:00 alle 18:30."),
    ("What are the weekend hours for GL-23?", "Hi! Our Green Lounge (GL-23) is open on weekends from 09:00 to 18:30. Enjoy your visit!"),
    ("Che orari fa GL-23 nel weekend?", "GL-23: sabato e domenica 09:00-18:30"),
])
async def test_verified_weekend(monkeypatch, question, answer):
    row = "GL-23 | Green Lounge | 09:00-18:30 | Sat-Sun"
    ev = await prepare(monkeypatch, question, row)
    assert ev and ev.validate(EsitoValidazione("none", answer)).azione == "none"
    for other in (answer.replace("18:30", "18:00"), answer.replace("GL", "XL"),
                  answer + " Monday too.", "GL-23: weekends 18:30-09:00", "GL-23: Monday 09:00-18:30"):
        assert ev.validate(EsitoValidazione("none", other)).azione == "block"
    conflict = await prepare(monkeypatch, question, row, row.replace("09:00", "10:00"))
    assert conflict.validate(EsitoValidazione("none", answer)).azione == "block"


@pytest.mark.asyncio
async def test_notice_not_opening_hours(monkeypatch):
    ev = await prepare(monkeypatch, "How many hours in advance must I book AB-45?",
                       "AB-45 | Full detail | advance booking 48h")
    assert ev and "hours" not in ev.request.sub_intents
    assert ev.validate(EsitoValidazione("none", "Book AB-45 at least 48 hours in advance.")).azione == "none"
    assert ev.validate(EsitoValidazione("none", "Book AB-45 at least 12 hours in advance.")).azione == "block"
    assert ev.validate(EsitoValidazione("none", "AB-45 is available at 13:15.")).azione == "block"


@pytest.mark.asyncio
@pytest.mark.parametrize("question,line", [
    ("Is the discount ZA-23 still valid?", "Expired 2026-03-01: ZA-23 = 29 EUR"),
    ("Posso usare il codice ZA-23?", "Promo scaduta 2026-04-04: ZA-23 | 29 EUR"),
])
async def test_no_current_claim_from_expired_row(monkeypatch, question, line):
    assert await prepare(monkeypatch, question, line) is None


@pytest.mark.asyncio
async def test_clarify_without_guessing_and_clock(monkeypatch):
    ev = await prepare(monkeypatch, "How much is it?", "ZA-24 | Shampoo | 29 EUR")
    assert ev.clarification_text.startswith("Which product")
    ev = await prepare(monkeypatch, "Are you open tomorrow?", "Special exception 2027-01-02: closed")
    assert ev.request.resolved_dates == ("2027-01-02",)
    assert ev.validate(EsitoValidazione("none", "Closed.")).azione == "none"
    assert ev.validate(EsitoValidazione("none", "Open 08:00-17:00.")).azione == "block"
