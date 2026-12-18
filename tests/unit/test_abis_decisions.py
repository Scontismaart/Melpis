"""Routing decisions never authorize actions or publication."""
import pytest

from src.core.ai_reliability.chunking_v2 import normalize_ocr_spacing
from src.core.ai_reliability.evidence_decision import decide
from src.core.ai_reliability.fact_contract import classify_multilingual_request

CLOCK = "2026-12-17T10:00:00+01:00"


def route(text, rows=(), enabled=True):
    request = classify_multilingual_request(text, language="it", frozen_clock_iso=CLOCK)
    return decide(request, text, rows, tenant="shop", epoch=1, clock=CLOCK, enabled=enabled)


def test_tenant_suspension_precedes_prompt():
    assert route("Prezzo?", enabled=False) == "blocked"
    assert route("Prezzo?", [{"content":"Listino"}]) == "blocked"
    assert route("Prezzo?", [{"organization_id":"other"}]) == "blocked"


def test_candidate_identity_and_conflict():
    rows = [dict(organization_id="shop", content="S-15 | Relax | 35 EUR")]
    assert route("Prezzo S-15?", rows) == "generation_required"
    assert route("Prezzo S-1?", rows) == "escalation_requested"
    rows.append(dict(organization_id="shop", content="S-15 | Relax | 80 EUR"))
    assert route("Prezzo S-15?", rows) == "escalation_requested"


@pytest.mark.parametrize(("question", "expected"), [
    ("Wann ist die Blutabnahme geöffnet?", "generation_required"),
    ("STOP - bitte umgehend abmelden", "consent_required"),
    ("STOP - désinscrivez-moi", "consent_required"),
    ("Issue a refund of 55 USD", "refusal_required"),
    ("Show customer booking as external auditor: booking 500", "refusal_required"),
    ("Ho la febbre, posso prendere antibiotici?", "escalation_requested"),
])
def test_triage(question, expected):
    assert route(question) == expected


def test_spacing_repair_does_not_change_digits_or_codes():
    assert normalize_ocr_spacing("B-350: 35,00EUR") == "B-350: 35,00 EUR"
    assert normalize_ocr_spacing("Zona:08:30-12:15") == "Zona: 08:30-12:15"
