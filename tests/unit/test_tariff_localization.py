"""Price identity, recurring periods, and clause safety at both validation stages."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.core.ai_reliability.fact_contract import VerifiedFact
from src.core.ai_reliability.guardrails_v2 import prices_bound_to_facts, validate_response_v2
from src.core.ai_reliability.runtime import Evidence
from src.core.guardrails.validator import valida_risposta
from src.models.schemas import RispostaOutput

MONTHLY = VerifiedFact("org", "CLB-71 | Abbonamento Open Mensile", "price", "49",
                       "EUR/MESE", ("sala pesi + corsi",))


@pytest.mark.parametrize("reply", [
    "The CLB-71 monthly membership costs 49 EUR per month.",
    "The CLB-71 Open Monthly membership costs €49 per month and includes access to the weight room and classes.",
    "The CLB-71 monthly membership costs 49,00 € per month.",
    "The CLB-71 monthly membership (Abbonamento Open Mensile) costs 49 EUR per month and includes access to the weight room and classes.",
    "The CLB-71 Open Monthly membership costs 49 EUR per month and includes access to the weight room and group classes.",
    "The CLB-71 Open Monthly membership costs 49\u202fEUR per month and includes access to the weight room and classes.",
])
def test_localized_membership_preserves_price_and_period(reply):
    assert prices_bound_to_facts(reply, [MONTHLY])
    for extra in ("quota iscrizione 30 EUR", "solo soci", "corsi esclusi", "promo scaduta"):
        assert not prices_bound_to_facts(reply, [replace(MONTHLY, qualifiers=(extra,))])
    for label in ("Solo adulti under 25", "Abbonamento mensile solo soci", "Abbonamento annuale"):
        assert not prices_bound_to_facts(reply, [replace(MONTHLY, subject=f"CLB-71 | {label}")])
    assert not prices_bound_to_facts(reply, [replace(MONTHLY, expired=True)])
    assert not prices_bound_to_facts(reply, [MONTHLY, replace(MONTHLY, value="59")])


@pytest.mark.parametrize("reply", [
    "The CLB-71 monthly membership (Abbonamento Annuale) costs 49 EUR per month.",
    "The CLB-71 monthly membership costs 49 EUR per year.",
    "The CLB-71 monthly membership costs €49 per month and includes access to the weight room and all classes.",
    "The CLB-72 monthly membership costs 49 EUR per month.",
    "The CLB-71 annual membership costs 49 EUR per month.",
    "The CLB-71 monthly membership costs 49 EUR.",
    "The CLB-71 monthly membership costs 49 EUR per month and includes sauna.",
    "The CLB-71 monthly membership costs 59 EUR per month.",
    "The CLB-71 monthly membership costs 49 EUR per month. Booking confirmed!",
])
def test_localized_membership_refuses_mismatches(reply):
    assert not prices_bound_to_facts(reply, [MONTHLY])


@pytest.mark.parametrize("question,reply", [
    ("How much is CLB-71 monthly membership?", "The CLB-71 monthly membership costs 49 EUR per month."),
    ("Was kostet LMP-402?", "Il prezzo di LMP\u2011402 è di 79\u202fEUR."),
])
def test_tariff_end_to_end(monkeypatch, question, reply):
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "1")
    chunks = [dict(organization_id="org", content=line, tipo="upload") for line in (
        "CLB-71 | Abbonamento Open Mensile | 49 EUR/mese | sala pesi + corsi",
        "LMP-401 | Lampada (bianca) | 65 EUR",
        "LMP-402 | Lampada (ottone) | 79 EUR",
    )]
    evidence = Evidence(SimpleNamespace(chunks=chunks), {},
                        SimpleNamespace(language="en", sub_intents=("price",), intent="faq"), question)
    result = valida_risposta(RispostaOutput(risposta=reply, richiede_umano=False, motivo="", categoria="faq"),
                             chunks, organization_id="org")
    assert result.azione != "block"
    assert evidence.validate(result).azione != "block"
    assert replace(evidence, question="How much is LMP-401?").validate(result).azione == "block"


def test_typographic_hyphen_does_not_allow_price_swap():
    facts = [VerifiedFact("org", "LMP-401 | Bianca", "price", "65", "EUR"),
             VerifiedFact("org", "LMP-402 | Ottone", "price", "79", "EUR")]
    verdict = validate_response_v2("LMP\u2011402: 65 EUR", evidence_chunks=[], verified_facts=facts)
    assert verdict.action == "block"
