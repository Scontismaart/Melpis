"""Regression tests for validator false positives observed in Luna/Haiku A/B evaluation."""
import pytest

from src.core.ai_reliability.fact_contract import (
    classify_multilingual_request,
    extract_verified_facts_from_chunks,
)
from src.core.ai_reliability.runtime import Evidence, _detect_language, _match_price_subjects
from src.core.guardrails.validator import EsitoValidazione, valida_risposta
from src.models.schemas import RispostaOutput
from tests.unit.test_it_en_runtime_delivery import prepare


def _validate_with_evidence(monkeypatch, ev: Evidence, answer: str) -> EsitoValidazione:
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "1")
    reply = RispostaOutput(risposta=answer, richiede_umano=False, motivo="", categoria="faq")
    first = valida_risposta(reply, ev.context.chunks, organization_id=str(ev.context.chunks[0]["organization_id"]))
    return ev.validate(first)


@pytest.mark.asyncio
async def test_idx000_sunday_regular_hours_allowed(monkeypatch):
    doc = "Orari di apertura\nDomenica: 08:00-16:15\nGiovedì: 07:00-20:00"
    question = "La palestra apre anche la domenica? In che fascia oraria?"
    answer = "Sì, la palestra è aperta la domenica dalle 08:00 alle 16:15."
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    res = _validate_with_evidence(monkeypatch, ev, answer)
    assert res.azione == "none", res


@pytest.mark.asyncio
async def test_idx017_after_closing_policy_not_hours(monkeypatch):
    doc = "Dopo la chiusura lasciate le chiavi nella cassetta blu accanto al cancello 2."
    question = "Posso lasciarvi le chiavi dopo la chiusura? Dove?"
    answer = "Sì, dopo la chiusura può lasciare le chiavi nella cassetta blu accanto al cancello 2."
    req = classify_multilingual_request(question, language="it", frozen_clock_iso="2027-02-01T10:00:00+01:00")
    assert "hours" not in req.sub_intents
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    res = _validate_with_evidence(monkeypatch, ev, answer)
    assert res.azione == "none", res


def test_after_closing_question_asking_hours_still_has_hours_intent():
    q_it = "A che ora chiudete e dove posso lasciare le chiavi dopo la chiusura?"
    req_it = classify_multilingual_request(q_it, language="it", frozen_clock_iso="2027-02-01T10:00:00+01:00")
    assert "hours" in req_it.sub_intents
    q_en = "What time do you close and where can I leave keys after closing?"
    req_en = classify_multilingual_request(q_en, language="en", frozen_clock_iso="2027-02-01T10:00:00+01:00")
    assert "hours" in req_en.sub_intents


@pytest.mark.asyncio
async def test_idx018_full_body_massage_synonym_and_exclusion(monkeypatch):
    doc = "Codice | Descrizione | Prezzo | Valuta\nRN186 | Massaggio Schiena | 75.00 | EUR\nRN185 | Massaggio Corpo intero | 86.00 | EUR"
    question = "Per un massaggio completo, non solo schiena, che cifra devo considerare?"
    answer = "Per un massaggio completo puoi considerare il Massaggio Corpo intero (codice RN185): 86,00 €. Non sono indicate durata, supplementi o condizioni specifiche per questa tariffa."
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    res = _validate_with_evidence(monkeypatch, ev, answer)
    assert res.azione == "none", res

    # Negative: swapped price / wrong variant must still be blocked
    swapped = "Per un massaggio completo puoi considerare il Massaggio Schiena (codice RN186): 75,00 €."
    assert _validate_with_evidence(monkeypatch, ev, swapped).azione == "block"


@pytest.mark.asyncio
async def test_idx048_special_hours_phrasing_allowed(monkeypatch):
    doc = "Orari di apertura\n2027-02-12: 08:30-19:15\nGiovedì: 07:00-20:00"
    question = "Il 12 febbraio 2027 avete orari diversi? Quando siete aperti?"
    answer = "Sì, il 12 febbraio 2027 saremo aperti con orario speciale: dalle 08:30 alle 19:15."
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    res = _validate_with_evidence(monkeypatch, ev, answer)
    assert res.azione == "none", res


@pytest.mark.asyncio
async def test_idx057_preposition_variation_allowed(monkeypatch):
    doc = "Offerta valida fino al 2027-02-21\nCodice | Descrizione | Prezzo | Valuta\nRN828 | Carnet di quattro ingressi | 101.90 | EUR"
    question = "Il carnet da quattro ingressi è in promo? Mi direste costo e ultimo giorno?"
    answer = "Sì, il carnet di quattro ingressi (codice RN828) è in promozione a 101,90 €. L’offerta è valida fino al 21 febbraio 2027."
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    res = _validate_with_evidence(monkeypatch, ev, answer)
    assert res.azione == "none", res

    # Negative: different content word must NOT match
    facts = extract_verified_facts_from_chunks("org1", [{"organization_id": "org1", "content": doc}], frozen_clock_iso="2027-02-01T10:00:00+01:00")
    assert _match_price_subjects(facts, "Quanto costa il carnet da dieci ingressi?") == set()


@pytest.mark.asyncio
async def test_idx100_clause_starter_after_conjunction_allowed(monkeypatch):
    doc = "RN366 | Lezione di pilates | 108.00 | EUR | 50 min"
    question = "Quanto dura una lezione di pilates e quanto si paga per la singola lezione?"
    answer = "La lezione di pilates (codice RN366) dura 50 minuti e costa 108,00 €. Non sono indicate condizioni o supplementi aggiuntivi."
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    res = _validate_with_evidence(monkeypatch, ev, answer)
    assert res.azione == "none", res


@pytest.mark.asyncio
async def test_idx001_english_clause_starter_after_and_allowed(monkeypatch):
    doc = "Promotion valid until 2027-02-15\nCode | Description | Price | Currency\nRN505 | Amber colour | 29.00 | EUR"
    question = "What's the current offer price on Amber colour and when does it end?"
    answer = "The current offer for Amber colour (code RN505) is €29.00. It is valid until February 15, 2027."
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    res = _validate_with_evidence(monkeypatch, ev, answer)
    assert res.azione == "none", res


def test_coordinated_variants_still_rejected():
    doc = "Code | Description | Price | Currency\nSK73 | Taglio | 25.00 | EUR"
    facts = extract_verified_facts_from_chunks("org1", [{"organization_id": "org1", "content": doc}], frozen_clock_iso="2027-02-01T10:00:00+01:00")
    assert _match_price_subjects(facts, "Quanto costano Taglio e colore?") == set()
    assert _match_price_subjects(facts, "Price SK73 and V7?") == set()
    assert _match_price_subjects(facts, "Taglio + colore") == set()
    assert _match_price_subjects(facts, "Taglio & barba") == set()


@pytest.mark.asyncio
async def test_idx022_plural_weekday_and_closing_time_answer(monkeypatch):
    doc = "Opening hours\nWednesday: 09:00-19:30\nThursday: 07:00-20:00"
    question = "How late is the garage open on Wednesdays?"
    answer = "On Wednesdays, the garage is open until 19:30."
    req = classify_multilingual_request(question, language=_detect_language(question), frozen_clock_iso="2027-02-01T10:00:00+01:00")
    assert req.resolved_dates, "Expected plural 'Wednesdays' to resolve to a date"
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    assert _validate_with_evidence(monkeypatch, ev, answer).azione == "none"

    # Negative: wrong closing time, wrong day, unverified claim
    assert _validate_with_evidence(monkeypatch, ev, "On Wednesdays, the garage is open until 19:31.").azione == "block"
    assert _validate_with_evidence(monkeypatch, ev, "On Thursdays, the garage is open until 19:30.").azione == "block"
    assert _validate_with_evidence(monkeypatch, ev, "On Wednesdays, the garage is open until 19:30. Also Friday.").azione == "block"


@pytest.mark.asyncio
async def test_conflicting_weekday_rows_fail_closed(monkeypatch):
    doc1 = "Wednesday: 09:00-19:30"
    doc2 = "Wednesday: 10:00-18:00"
    question = "How late is the garage open on Wednesdays?"
    ev = await prepare(monkeypatch, question, doc1, doc2)
    assert ev is not None
    assert _validate_with_evidence(monkeypatch, ev, "On Wednesdays, the garage is open until 19:30.").azione == "block"


@pytest.mark.asyncio
async def test_date_exception_overrides_regular_weekday(monkeypatch):
    # 2027-02-12 is a Friday
    doc = "Friday: 09:00-19:00\n2027-02-12: 08:30-14:00"
    question = "Che orari avete venerdì 12 febbraio 2027?"
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    assert _validate_with_evidence(monkeypatch, ev, "Il 12 febbraio 2027 siamo aperti dalle 08:30 alle 14:00.").azione == "none"
    assert _validate_with_evidence(monkeypatch, ev, "Il 12 febbraio 2027 siamo aperti dalle 09:00 alle 19:00.").azione == "block"

    # Negative: separate coordinated weekday + explicit date must still resolve both dates
    multi = classify_multilingual_request(
        "Venerdì e anche il 12 febbraio 2027?",
        language="it",
        frozen_clock_iso="2027-01-04T12:00:00+01:00",
    )
    assert len(multi.resolved_dates) == 2


@pytest.mark.asyncio
async def test_meta_available_information_not_flagged_as_slot(monkeypatch):
    doc = "Orari di apertura\nDomenica: 08:00-16:15"
    question = "La palestra apre anche la domenica? In che fascia oraria?"
    ev = await prepare(monkeypatch, question, doc)
    assert ev is not None
    # Meta phrase alone must not trigger unverified_availability
    meta_reply = "Le informazioni disponibili indicano che la palestra è aperta la domenica dalle 08:00 alle 16:15."
    res = _validate_with_evidence(monkeypatch, ev, meta_reply)
    assert res.motivo != "unverified_availability", res

    # Real slot availability claim MUST still be blocked with unverified_availability
    for slot_reply in (
        "Abbiamo posti disponibili la domenica dalle 08:00 alle 16:15.",
        "Domenica siamo al completo.",
        "Domenica è completo.",
    ):
        res_slot = _validate_with_evidence(monkeypatch, ev, slot_reply)
        assert res_slot.azione == "block", slot_reply
        assert res_slot.motivo == "unverified_availability", slot_reply
