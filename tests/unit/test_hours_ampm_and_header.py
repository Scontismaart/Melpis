"""Regression & security tests for 12h AM/PM clock normalization, curly apostrophes,
and verified weekday / dated-exception prompt headers.
"""
import json
import pytest

from src.core.ai_reliability.runtime import Evidence
from src.core.guardrails.validator import EsitoValidazione, valida_risposta
from src.models.schemas import RispostaOutput
from tests.unit.test_it_en_runtime_delivery import prepare


def _validate(monkeypatch, ev: Evidence, answer: str) -> EsitoValidazione:
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "1")
    reply = RispostaOutput(risposta=answer, richiede_umano=False, motivo="", categoria="faq")
    first = valida_risposta(reply, ev.context.chunks, organization_id=str(ev.context.chunks[0]["organization_id"]))
    return ev.validate(first)


@pytest.mark.asyncio
@pytest.mark.parametrize("doc,question,answer,org_name", [
    ("Opening hours\nWednesday: 09:30-18:30\nMonday: 07:00-20:30",
     "What are your opening hours on Wednesday?",
     "We\u2019re open on Wednesday from 9:30 AM to 6:30 PM.", "Ivory Spa 22"),
    ("Opening hours\nTuesday: 10:00-19:00\nMonday: 07:00-20:30",
     "When is the shop open on Tuesdays?",
     "The shop is open on Tuesdays from 10:00 AM to 7:00 PM.", "Alder Shop 24"),
    ("Opening hours\n2027-04-16: 08:30-14:00\nFriday: 06:00-21:30",
     "What hours will you be open on April 16, 2027?",
     "We\u2019ll be open from 8:30 AM to 2:00 PM on April 16, 2027.", "Titan Gym 41"),
    ("Opening hours\n2027-04-22: 10:00-15:00\nThursday: 09:00-19:30",
     "Do you have special hours on April 22, 2027? When are you open?",
     "Yes. On April 22, 2027, our special opening hours are 10:00 AM\u20133:00 PM.", "Cloud Spa 42"),
    ("Opening hours\n2027-04-26: 11:30-17:00\nMonday: 09:00-18:30",
     "I am visiting on April 26, 2027. What hours are you open?",
     "On April 26, 2027, we\u2019ll be open from 11:30 AM to 5:00 PM.", "Amber Hair 44"),
    ("Opening hours\nThursday: 08:00-18:45\nTuesday: 08:00-16:30",
     "How late is the garage open on Thursdays?",
     "The garage is open until 6:45 PM on Thursdays.", "Eastside Garage 54"),
    ("Opening hours\nWednesday: 09:00-19:45\nTuesday: 08:00-16:30",
     "How late are you open on Wednesdays?",
     "We\u2019re open until 7:45 PM on Wednesdays.", "Pearl Salon 56"),
])
async def test_v2_real_ampm_and_curly_apostrophe_replies_pass(monkeypatch, doc, question, answer, org_name):
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    ev = Evidence(
        ev.context,
        {**ev.profile, "nome": org_name},
        ev.request,
        ev.question,
        ev.clarification_text,
        ev.business_day,
        ev.business_zone,
    )
    res = _validate(monkeypatch, ev, answer)
    assert res.azione == "none", (question, answer, res)


@pytest.mark.asyncio
async def test_ampm_negative_fail_closed(monkeypatch):
    doc = "Opening hours\nWednesday: 09:30-18:30"
    ev = await prepare(monkeypatch, "What are your opening hours on Wednesday?", doc)
    assert ev is not None
    for bad in (
        "We're open on Wednesday from 9:30 PM to 6:30 PM.",     # 21:30 != 09:30
        "We're open on Wednesday from 9:30 AM to 6:31 PM.",     # 18:31 != 18:30
        "Closed. We're open on Wednesday from 9:30 AM to 6:30 PM.",
    ):
        assert _validate(monkeypatch, ev, bad).azione == "block", bad

    doc_noon = "Opening hours\nThursday: 12:00-18:00"
    ev_noon = await prepare(monkeypatch, "What are your opening hours on Thursday?", doc_noon)
    assert _validate(monkeypatch, ev_noon, "We're open on Thursday from 12:00 AM to 6:00 PM.").azione == "block"


@pytest.mark.asyncio
async def test_prepare_injects_verified_headers_and_skips_conflicts(monkeypatch):
    ev_exc = await prepare(
        monkeypatch,
        "What hours on April 16, 2027?",
        "2027-04-16: 08:30-14:00\nFriday: 06:00-21:30",
    )
    payload_exc = json.loads(ev_exc.context.testo)
    assert payload_exc[0]["special_hours_override_regular_hours"] == "08:30-14:00"
    assert "ONLY" in payload_exc[0]["instruction"]

    ev_wd = await prepare(monkeypatch, "What hours on Wednesday?", "Wednesday: 09:30-18:30")
    payload_wd = json.loads(ev_wd.context.testo)
    assert payload_wd[0]["verified_weekday_opening_hours"] == "09:30-18:30"

    ev_conflict = await prepare(
        monkeypatch, "What hours on Wednesday?", "Wednesday: 09:30-18:30", "Wednesday: 10:00-17:00"
    )
    payload_conflict = json.loads(ev_conflict.context.testo)
    assert "verified_weekday_opening_hours" not in payload_conflict[0]
