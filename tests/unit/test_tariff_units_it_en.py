"""Customer-visible tariff validation in Italian and English."""
from types import SimpleNamespace

import pytest

from src.core.ai_reliability.runtime import Evidence
from src.core.guardrails.validator import valida_risposta
from src.models.schemas import RispostaOutput


def validated(monkeypatch, price, reply, *, tenant="org"):
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "1")
    chunks = [dict(organization_id=tenant, content=f"ABC-123 | Menu 60 min | {price}", tipo="upload")]
    request = SimpleNamespace(language="en", sub_intents=("price",), intent="faq")
    response = RispostaOutput(risposta=reply, richiede_umano=False, motivo="", categoria="faq")
    first = valida_risposta(response, chunks, organization_id="org")
    return Evidence(SimpleNamespace(chunks=chunks), {}, request, "How much is ABC-123?").validate(first)


@pytest.mark.parametrize("price,reply", [
    ("34.50 EUR (per person)", "La tariffa per il Menu 60 min (codice ABC-123) è di 34,50 € a persona."),
    ("34.50 € (a persona)", "The Menu 60 min (ABC‑123) costs €34.50 per person."),
    ("34.50 EUR (per seduta)", "ABC-123 is €34.50 per session."),
    ("34.50 EUR (per night)", "ABC-123 costa 34,50 EUR a notte."),
    ("34.50 EUR/mese", "ABC-123 costs €34.50 per month."),
    ("34.50 EUR/month", "ABC-123 costa 34,50 € al mese."),
    ("34.50 | EUR/notte", "ABC-123 costs €34.50 per night."),
])
def test_localized_charge(monkeypatch, price, reply):
    assert validated(monkeypatch, price, reply).azione != "block"
    assert validated(monkeypatch, price, reply, tenant="elsewhere").azione == "block"


@pytest.mark.parametrize("reply", [
    "ABC-123 costs €34.50 per session.",
    "ABC-123 costs €34.50.",
    "ABC-123 costs €34.50 per person and includes lunch.",
    "ABC-123 costs €12 per person.",
    "ABC-124 costs €34.50 per person.",
    "ABC-123 costs €34.50 per person, €5 deposit.",
    "ABC-123 costs €34.50 per person per month.",
    "ABC-123 does not cost €34.50 per person.",
])
def test_unsupported_charge(monkeypatch, reply):
    assert validated(monkeypatch, "34.50 EUR (a persona)", reply).azione == "block"


@pytest.mark.parametrize("price", [
    "34.50 EUR (per person) | solo soci",
    "34.50 | EUR | per person | escluso sabato",
    "34.50 EUR | per person | deposito 15 EUR",
])
def test_preserve_other_conditions(monkeypatch, price):
    assert validated(monkeypatch, price, "ABC-123 costs €34.50 per person.").azione == "block"


@pytest.mark.parametrize("reply", [
    "ABC-123 costs €34.50 per month instead of €34.50 per year.",
    "ABC-123 annual costs €34.50 per month.",
    "ABC-123 costa 34,50 EUR/mese a persona.",
    "ABC-123 costs €34.50 per year.",
])
def test_no_competing_period(monkeypatch, reply):
    assert validated(monkeypatch, "34.50 EUR/mese", reply).azione == "block"
