"""Resolve embedded product attributes only against a verified tariff."""
from types import SimpleNamespace

import pytest

from src.core.ai_reliability.evidence_decision import decide
from src.core.ai_reliability.fact_contract import classify_multilingual_request
from src.core.ai_reliability.runtime import Evidence
from src.core.guardrails.validator import valida_risposta
from src.models.schemas import RispostaOutput

CLOCK = "2026-12-17T10:00:00+01:00"
ROWS = ("SK73 | Trail helmet V7 | 61.00 | EUR", "SK73 | Trail helmet V7 | 320 grams")


def route(question, lines=ROWS):
    chunks = [{"organization_id": "shop", "content": line, "tipo": "upload"} for line in lines]
    request = classify_multilingual_request(question, language="en", frozen_clock_iso=CLOCK)
    decision = decide(request, question, chunks, tenant="shop", epoch=1, clock=CLOCK)
    return decision, Evidence(SimpleNamespace(chunks=chunks), {}, request, question)


def accepts(monkeypatch, question, answer, lines=ROWS):
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "1")
    decision, evidence = route(question, lines)
    if decision != "generation_required":
        return False
    reply = RispostaOutput(risposta=answer, richiede_umano=False, motivo="", categoria="faq")
    first = valida_risposta(reply, evidence.context.chunks, organization_id="shop")
    return evidence.validate(first).azione != "block"


@pytest.mark.parametrize("name", ["Trail helmet V7", "V7 trail helmet"])
def test_name_with_descriptor(monkeypatch, name):
    assert accepts(monkeypatch, f"How much is the {name} SK73?",
                   f"The {name} model SK73 is priced at €61.00. It weighs 320 grams.")


@pytest.mark.parametrize("question,answer", [
    ("Price SK73 and V7?", "SK73 costs €61."),
    ("Price of the V6 trail helmet SK73?", "SK73 costs €61."),
    ("Price of SK73?", "The V8 trail helmet SK73 costs €61."),
    ("Price of SK73?", "The V7 trail helmet SK74 costs €61."),
    ("Price of SK73?", "SK73 and V7 cost €61."),
    ("Price of SK73?", "The V7 trail helmet SK73 costs €62."),
    ("Price of SK73?", "The V7 trail helmet SK73 costs €61. V7 costs €61."),
])
def test_unresolved_or_swapped_codes(monkeypatch, question, answer):
    assert not accepts(monkeypatch, question, answer)


def test_descriptor_also_sold_as_code(monkeypatch):
    lines = (*ROWS, "V7 | Hiking boots | 77.00 | EUR")
    assert not accepts(monkeypatch, "How much is the V7 trail helmet SK73?", "SK73 costs €61.", lines)
    assert accepts(monkeypatch, "How much is V7?", "V7 costs €77.", lines)


def test_missing_price_is_not_missing_detail():
    lines = ("UH82 | Group training | 35 minutes",)
    assert route("What does UH82 cost?", lines)[0] == "escalation_requested"
    assert route("Quanto costa UH82?", lines)[0] == "escalation_requested"
    assert route("How much time does UH82 take?", lines)[0] == "generation_required"
    assert route("How long is UH82?", lines)[0] == "generation_required"
    assert route("How much notice to cancel UH82?", lines)[0] == "generation_required"


def test_header_tariff_and_multiple_units(monkeypatch):
    lines = ("Code | Name | Price | Currency\nSK73 | Trail helmet V7 | 61.00 | EUR",)
    assert accepts(monkeypatch, "Price for V7 trail helmet SK73?", "SK73 costs €61.", lines)
