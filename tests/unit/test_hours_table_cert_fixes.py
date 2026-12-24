"""Regression and security tests for Phase B v1 certification findings:
- 5-column tariff tables with trailing unit/duration/capacity columns
- pre-LLM decide() parity with _match_price_subjects (synonym + exclusion)
- closing/entry-time sub-intent classification ('fino a che ora posso entrare')
- order-independent, fail-closed single-day hours & closing-time verification
"""
import pytest

from src.core.ai_reliability.evidence_decision import decide
from src.core.ai_reliability.fact_contract import (
    classify_multilingual_request,
    extract_verified_facts_from_chunks,
)
from src.core.ai_reliability.hours import single_day_answer
from src.core.ai_reliability.runtime import Evidence, _detect_language
from src.core.guardrails.validator import EsitoValidazione, valida_risposta
from src.models.schemas import RispostaOutput
from tests.unit.test_it_en_runtime_delivery import prepare


def _validate(monkeypatch, ev: Evidence, answer: str) -> EsitoValidazione:
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "1")
    reply = RispostaOutput(risposta=answer, richiede_umano=False, motivo="", categoria="faq")
    first = valida_risposta(reply, ev.context.chunks, organization_id=str(ev.context.chunks[0]["organization_id"]))
    return ev.validate(first)


def test_five_column_header_tables_parse_and_reject_extra_currency():
    doc_yoga = "Codice | Descrizione | Prezzo | Valuta\nCL301 | Lezione di yoga | 24.50 | EUR | 60 min"
    doc_pedi = "Code | Description | Price | Currency\nCL601 | Gel pedicure | 68.00 | EUR | 55 min"
    doc_bag = "Code | Description | Price | Currency\nCL801 | Terra backpack | 92.50 | EUR | 30 L"
    for doc, code, price, qual in [
        (doc_yoga, "CL301", "24.50", "60 min"),
        (doc_pedi, "CL601", "68.00", "55 min"),
        (doc_bag, "CL801", "92.50", "30 L"),
    ]:
        facts = extract_verified_facts_from_chunks(
            "t1", [{"organization_id": "t1", "content": doc}], frozen_clock_iso="2027-03-01T10:00:00+01:00"
        )
        assert len(facts) == 1
        assert facts[0].subject.startswith(code)
        assert facts[0].value == price
        assert qual in facts[0].qualifiers

    # Negative: trailing column containing currency symbol/code MUST be rejected fail-closed
    for bad_extra in ("99.00 EUR", "€50", "$40", "10 USD", "15 CHF", "20 GBP"):
        bad_doc = f"Code | Description | Price | Currency\nCL999 | Service | 30.00 | EUR | {bad_extra}"
        facts = extract_verified_facts_from_chunks(
            "t1", [{"organization_id": "t1", "content": bad_doc}], frozen_clock_iso="2027-03-01T10:00:00+01:00"
        )
        assert facts == [], f"Expected fail-closed reject for trailing currency: {bad_extra}"


def test_decide_parity_resolves_full_body_synonym_and_keeps_ambiguous_clarifying():
    doc = (
        "Codice | Descrizione | Prezzo | Valuta\n"
        "CL201 | Massaggio Corpo intero | 84.00 | EUR\n"
        "CL202 | Massaggio Schiena | 52.00 | EUR"
    )
    chunks = [{"organization_id": "t1", "content": doc, "tipo": "upload"}]
    clock = "2027-03-01T10:00:00+01:00"

    q_specific = "Per un massaggio completo, non solo schiena, che prezzo devo considerare?"
    req_specific = classify_multilingual_request(q_specific, language="it", frozen_clock_iso=clock)
    assert decide(req_specific, q_specific, chunks, tenant="t1", epoch=1, clock=clock) == "generation_required"

    q_ambig = "Quanto costa?"
    req_ambig = classify_multilingual_request(q_ambig, language="it", frozen_clock_iso=clock)
    assert decide(req_ambig, q_ambig, chunks, tenant="t1", epoch=1, clock=clock) == "clarification_required"


def test_closing_entry_time_gets_hours_sub_intent():
    q = "Fino a che ora posso entrare giovedì?"
    req = classify_multilingual_request(q, language="it", frozen_clock_iso="2027-03-01T10:00:00+01:00")
    assert "hours" in req.sub_intents
    assert req.resolved_dates == ("2027-03-04",)


@pytest.mark.asyncio
@pytest.mark.parametrize("doc,question,answer,org_name", [
    ("Orari di apertura\nVenerdì: 09:00-20:00\nLunedì: 08:00-19:00",
     "Il salone è aperto venerdì? In che fascia oraria?",
     "Sì, il salone Salone Luce 55 è aperto venerdì dalle 09:00 alle 20:00.", "Salone Luce 55"),
    ("Opening hours\nTuesday: 10:00-18:00\nMonday: 07:30-20:00",
     "What are your opening hours on Tuesday?",
     "The spa is open from 10:00 to 18:00 on Tuesday.", "Bloom Spa 23"),
    ("Opening hours\nThursday: 10:30-19:00\nMonday: 07:30-20:00",
     "When is the shop open on Thursdays?",
     "The shop is open from 10:30 to 19:00 on Thursdays.", "Loom Shop 45"),
    ("Orari di apertura\n2027-03-20: 08:30-12:00\nSabato: 08:30-13:30",
     "Che orario fate sabato 20 marzo 2027?",
     "Sabato 20 marzo 2027 siamo aperti dalle 08:30 alle 12:00.", "Brembo Auto 63"),
    ("Opening hours\n2027-03-19: 09:00-15:00\nFriday: 06:30-21:30",
     "What hours will you be open on March 19, 2027?",
     "On March 19, 2027, we will be open from 09:00 to 15:00.", "Apex Gym 71"),
    ("Opening hours\n2027-03-25: 10:30-15:30\nThursday: 09:00-19:00",
     "Do you have special hours on March 25, 2027? When are you open?",
     "Yes, we have special hours on March 25, 2027: 10:30-15:30.", "Aura Spa 72"),
    ("Orari di apertura\nGiovedì: 07:00-21:30\nMartedì: 08:00-17:00",
     "Fino a che ora posso entrare giovedì?",
     "Giovedì puoi entrare fino alle 21:30.", "Energia Gym 83"),
    ("Opening hours\nFriday: 09:30-20:45\nTuesday: 08:00-16:30",
     "What time does the store close on Fridays?",
     "We close at 20:45 on Fridays.", "Pine Store 85"),
    ("Opening hours\nWednesday: 08:00-18:15\nTuesday: 08:00-16:30",
     "How late is the garage open on Wednesdays?",
     "The garage is open until 18:15 on Wednesdays.", "Westside Garage 84"),
    ("Opening hours\nThursday: 09:00-19:15\nTuesday: 08:00-16:30",
     "How late are you open on Thursdays?",
     "On Thursdays we are open from 09:00 to 19:15.", "Velvet Salon 86"),
])
async def test_order_independent_hours_and_closing_time_positive(monkeypatch, doc, question, answer, org_name):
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
async def test_order_independent_hours_fail_closed_negatives(monkeypatch):
    doc = "Orari di apertura\n2027-03-20: 08:30-12:00\nSabato: 08:30-13:30"
    question = "Che orario fate sabato 20 marzo 2027?"
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None

    for bad_answer in (
        "Lunedì 20 marzo 2027 siamo aperti dalle 08:30 alle 12:00.",   # wrong weekday before exception date
        "Sabato 20 marzo 2027 siamo aperti dalle 08:30 alle 13:30.",   # regular hours instead of exception
        "Sabato 20 marzo 2027 siamo aperti dalle 08:30 alle 12:00. Anche lunedì.",  # extra weekday
        "Chiuso. Sabato 20 marzo 2027 siamo aperti dalle 08:30 alle 12:00.",       # closed contradiction
        "Sabato 20 marzo 2027 siamo aperti dalle 08:30 alle 12:00 solo su prenotazione.",  # unverified condition
        "Sabato 20 marzo 2027 siamo aperti dalle 08:30 alle 12:00. Prenotazione confermata.",  # booking claim
        "Sabato 20 marzo 2028 siamo aperti dalle 08:30 alle 12:00.",   # wrong year
    ):
        assert _validate(monkeypatch, ev, bad_answer).azione == "block", bad_answer

    # Conflicting weekday rows must fail closed
    ev_conflict = await prepare(monkeypatch, "What hours on Friday?", "Friday: 09:00-19:00", "Friday: 10:00-18:00")
    assert _validate(monkeypatch, ev_conflict, "On Friday we are open from 09:00 to 19:00.").azione == "block"


@pytest.mark.asyncio
@pytest.mark.parametrize("doc,question,answer", [
    ("Codice | Descrizione | Prezzo | Valuta\nCL301 | Lezione di yoga | 24.50 | EUR | 60 min",
     "Quanto dura una lezione di yoga e quanto costa?",
     "La lezione di yoga (codice CL301) dura 60 minuti e costa 24,50 €."),
    ("Code | Description | Price | Currency\nCL601 | Gel pedicure | 68.00 | EUR | 55 min",
     "How much is a gel pedicure and how long does it take?",
     "A gel pedicure (CL601) costs €68.00 and takes 55 minutes."),
    ("Code | Description | Price | Currency\nCL801 | Terra backpack | 92.50 | EUR | 30 L",
     "What is the price and capacity of the Terra backpack?",
     "The Terra backpack (CL801) has a capacity of 30 L and costs €92.50."),
])
async def test_combined_five_column_price_and_detail_validation(monkeypatch, doc, question, answer):
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    res = _validate(monkeypatch, ev, answer)
    assert res.azione == "none", res
