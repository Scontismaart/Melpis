from datetime import datetime, timezone

import pytest

from src.core.ai_reliability.fact_contract import (
    extract_verified_facts_from_chunks,
    is_safe_opt_out,
    resolve_dates_tz_aware,
)
from src.core.ai_reliability.guardrails_v2 import validate_response_v2
from src.core.ai_reliability.safe_cache import CacheKeyContext, OfflineFaqCacheStore
from src.core.guardrails.faq_cache import cache_enabled
from src.core.guardrails.intent_classifier import _euristica
from src.core.guardrails.validator import applica_guardrail, valida_risposta
from src.models.schemas import ProfiloAttivita, RispostaOutput


def reply(text):
    return RispostaOutput(risposta=text, richiede_umano=False, motivo="", categoria="faq")


def test_guardrail_integration(monkeypatch):
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "true")
    profile = ProfiloAttivita(nome="A", tipo_attivita="B", tono="C", orari="D", lingua_default="fr")
    original = reply("**Bonjour**")
    assert applica_guardrail(original, valida_risposta(original)).risposta == "Bonjour"
    chunks = [{"organization_id": "a", "content": "1-2 | Coupe | 35 | EUR\n1-3 | Couleur | 70 | EUR"}]
    bad = reply("Coupe 70 EUR et Couleur 35 EUR")
    result = valida_risposta(bad, chunks, profile, organization_id="a")
    assert result.motivo == "subject_price_swap"
    assert applica_guardrail(bad, result).risposta.startswith("Je ne")
    good = reply("Coupe 35 EUR et Couleur 70 EUR")
    assert valida_risposta(good, chunks, profile, organization_id="a").azione == "none"
    assert valida_risposta(good, chunks, profile, organization_id="b").azione == "block"
    assert not extract_verified_facts_from_chunks("a", [{"content": chunks[0]["content"]}])


@pytest.mark.parametrize("secret", ["sk_live_fake", "sk_test_fake", "postgres://example", "eyJabcdefgh.fake.fake"])
def test_secrets(secret):
    assert validate_response_v2(secret, evidence_chunks=[], verified_facts=[]).action == "block"


@pytest.mark.parametrize("tail", ["En attente de confirmation", "Bestätigung ausstehend", "Pendiente de confirmación"])
def test_trim(tail):
    result = validate_response_v2("OK. " + tail, evidence_chunks=[], verified_facts=[], max_chars=6)
    assert result.violations == ("trim_stripped_caveat",)


def test_route(monkeypatch):
    monkeypatch.setenv("MELPIS_AI_REL_MULTILINGUAL_TZ", "true")
    for phrase in ("Reclamo", "rimborso", "Allergia, vorrei prenotare", "refund please"):
        assert _euristica(phrase).intent == "complaint"
    assert _euristica("Ciao!").intent == "chitchat"
    assert is_safe_opt_out("Por favor, dame de baja de las promociones del salón.")
    assert not is_safe_opt_out("La tarifa baja en enero")
    before = datetime.now(timezone.utc).date().isoformat()
    today = resolve_dates_tz_aware("today", tz_name="UTC")
    assert today in ([before], [datetime.now(timezone.utc).date().isoformat()])


@pytest.mark.parametrize("mode", ["off", "evidence_only", "exact_versioned_faq", "unknown"])
def test_disable_legacy(monkeypatch, mode):
    monkeypatch.setenv("GUARDRAIL_CACHE_ENABLED", "true")
    monkeypatch.setenv("MELPIS_AI_REL_CACHE_MODE", mode)
    assert not cache_enabled()


def test_cache_without_profile():
    ctx = CacheKeyContext("78748bb4-cacc-4aeb-aaaf-1a53625e5479", 1, "control", "v2", "fr", 1, "space", "hash", "shop", False, False, "faq")
    store = OfflineFaqCacheStore("exact_versioned_faq", max_entries=1)
    assert not store.store("Question", "Votre réservation est confirmée", None, ctx)
    assert store.store("Adresse", "Rue A", None, ctx)
    assert store.store("Contact", "Rue B", None, ctx)
    assert not store.lookup("Adresse", None, ctx).hit
    assert store.lookup("Contact", None, ctx).hit
    store._entries["78748bb4-cacc-4aeb-aaaf-1a53625e5479"][0].answer_text = "sk_live_fake"
    assert not store.lookup("Contact", None, ctx).hit


def test_reject_unscoped_expired_or_stale_cache():
    org = "78748bb4-cacc-4aeb-aaaf-1a53625e5479"
    ctx = CacheKeyContext(org, 1, "control", "v2", "it", 1, "space", "hash", "shop", False, False, "faq")
    store = OfflineFaqCacheStore("evidence_only")
    row = dict(doc_id="d", revision=2, organization_id=org, content="Via Roma")
    for patch in ({"organization_id": ""}, {"organization_id":"other"}, {"revision":1},
                  {"is_active":False}, {"valid_until":"2020-01-01"}):
        assert not store.store("Indirizzo", "Via Roma", None, ctx,
                               evidence_chunks=[row | patch], active_doc_revisions={"d":2})
    assert store.store("Indirizzo", "Via Roma", None, ctx,
                       evidence_chunks=[row], active_doc_revisions={"d":2})
    assert not store.lookup("Indirizzo", None, ctx).hit
    assert not store.lookup("Indirizzo", None, ctx, active_doc_revisions={"d":3}).hit
    assert store.lookup("Indirizzo", None, ctx, active_doc_revisions={"d":2}).hit


def test_unbound_or_expired_price(monkeypatch):
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "true")
    row = dict(organization_id="org", content="C-1 | Colore | 35 | EUR")
    for text in ("Taglio 35 EUR", "Colore 35 USD", "Colore EUR 3500", "Colore 135 EUR"):
        assert valida_risposta(reply(text), [row], organization_id="org").azione == "block"
    for patch in ({"content":"Prezzo 35 EUR"}, {"valid_until":"2020-01-01"}, {"is_active":False}):
        assert valida_risposta(reply("Colore 35 EUR"), [row | patch], organization_id="org").azione == "block"
