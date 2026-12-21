"""Offline unit tests for Activity 1: Commercial EU ZDR profile, spend modes, and preflight.

Zero real network calls, zero live credentials, synthetic tariffs only.
"""

from __future__ import annotations

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet


def _load_preflight():
    path = Path(__file__).resolve().parents[2] / "scripts" / "release_preflight.py"
    spec = importlib.util.spec_from_file_location("release_preflight", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.validate


validate_preflight = _load_preflight()
from src.core.commercial_ai_profile import (
    COMMERCIAL_GATEWAY,
    assert_spend_mode_allows_dispatch,
    compute_commercial_input_bound,
    is_stop_mode,
    load_commercial_openrouter_config,
    spend_mode,
    verify_commercial_dispatch,
)
from src.core.cost_policy import assert_model_allowed
from src.core.llm_client_policy import resolve_llm_client_policy
from src.core.llm_routing import LLMRouteRequest, route_llm
from src.core.startup_guard import assert_production_safe


_MODEL = "openai/gpt-oss-120b"
_PREFIXED = f"openrouter/{_MODEL}"
_UPSTREAM = "amazon-bedrock/eu-west-1"
_ENDPOINT_ID = "eda49f69-50b8-4385-9ecd-8452c15a8253"
_SYNTH_KEY = "synthetic-openrouter-test-token-commercial-key-0123456789"


def _commercial_env(monkeypatch, *, spend="bounded", extra=None):
    values = {
        "LLM_COST_POLICY": "commercial_bounded",
        "MELPIS_AI_SPEND_MODE": spend,
        "AI_PROVIDER": "openrouter",
        "OPENROUTER_API_KEY": _SYNTH_KEY,
        "OPENROUTER_COMMERCIAL_GATEWAY": COMMERCIAL_GATEWAY,
        "OPENROUTER_COMMERCIAL_MODEL": _MODEL,
        "OPENROUTER_COMMERCIAL_UPSTREAM": _UPSTREAM,
        "OPENROUTER_COMMERCIAL_ENDPOINT_ID": _ENDPOINT_ID,
        "OPENROUTER_COMMERCIAL_PROMPT_PRICE_USD": "0.00000020",
        "OPENROUTER_COMMERCIAL_COMPLETION_PRICE_USD": "0.00000080",
        "OPENROUTER_COMMERCIAL_REQUEST_PRICE_USD": "0",
        "OPENROUTER_COMMERCIAL_MAX_PROMPT_TOKENS": "8000",
        "OPENROUTER_COMMERCIAL_MAX_COMPLETION_TOKENS": "1000",
        "OPENROUTER_COMMERCIAL_MAX_COST_USD": "0.01",
        "OPENROUTER_COMMERCIAL_REASONING_REQUIRED": "true",
        "MELPIS_AI_GLOBAL_USD": "1.00",
    }
    if extra:
        values.update(extra)
    for k, v in values.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    return values


_HTTP_CLIENT = httpx.Client


def _mock_eu_catalog(monkeypatch, *, row_override=None, zdr_override=None):
    row = {
        "id": _ENDPOINT_ID,
        "tag": _UPSTREAM,
        "model_id": _MODEL,
        "provider_name": "Amazon Bedrock",
        "pricing": {"prompt": "0.00000020", "completion": "0.00000080", "request": "0"},
        "status": 0,
        "service_tier": "default",
        "safety_retention": False,
        "supported_parameters": ["max_tokens", "temperature", "stop"],
    }
    if row_override:
        row.update(row_override)
    zdr_row = dict(row)
    if zdr_override:
        zdr_row.update(zdr_override)

    data = {
        "/api/v1/models/user": [{
            "id": _MODEL,
            "canonical_slug": _MODEL,
            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "endpoints": ["/api/v1/chat/completions"],
            "pricing": dict(row["pricing"]),
        }],
        f"/api/v1/models/{_MODEL}/endpoints": {"id": _MODEL, "endpoints": [row]},
        "/api/v1/endpoints/zdr": [zdr_row],
    }
    requests = []
    real_client = _HTTP_CLIENT

    def handle(request):
        requests.append(request)
        assert request.url.host == "eu.openrouter.ai"
        path = request.url.raw_path.decode("ascii")
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps({"data": data[path]}).encode()))

    def create_client(**kwargs):
        assert kwargs["verify"] is True
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("src.core.commercial_ai_profile.httpx.Client", create_client)
    return data, requests


def test_spend_mode_and_stop_switch_fail_closed(monkeypatch):
    monkeypatch.delenv("MELPIS_AI_SPEND_MODE", raising=False)
    assert spend_mode() == "off"
    assert not is_stop_mode()

    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "stop")
    assert spend_mode() == "stop"
    assert is_stop_mode()
    with pytest.raises(RuntimeError, match="stop"):
        assert_spend_mode_allows_dispatch(commercial=False)
    with pytest.raises(RuntimeError, match="stop"):
        assert_spend_mode_allows_dispatch(commercial=True)

    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "unexpected_value")
    assert spend_mode() == "stop"
    assert is_stop_mode()
    with pytest.raises(RuntimeError, match="stop"):
        assert_spend_mode_allows_dispatch(commercial=False)


def test_commercial_cannot_be_bypassed_by_off_standard_free_or_fallback(monkeypatch):
    # off or missing spend mode cannot run commercial_bounded
    _commercial_env(monkeypatch, spend="off")
    with pytest.raises(RuntimeError, match="bounded"):
        assert_model_allowed(_PREFIXED)

    _commercial_env(monkeypatch, spend=None)
    with pytest.raises(RuntimeError, match="bounded"):
        assert_model_allowed(_PREFIXED)

    # Free-labeled model rejected in commercial_bounded
    _commercial_env(monkeypatch, spend="bounded")
    with pytest.raises(RuntimeError, match="Free|non autorizzato"):
        assert_model_allowed("openrouter/vendor/model:free")
    with pytest.raises(RuntimeError, match="non autorizzato"):
        assert_model_allowed("openrouter/openai/gpt-oss-20b")

    # standard policy rejected in production/staging
    monkeypatch.setenv("LLM_COST_POLICY", "standard")
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(RuntimeError, match="standard"):
        assert_model_allowed(_PREFIXED)
    monkeypatch.setenv("APP_ENV", "staging")
    with pytest.raises(RuntimeError, match="standard"):
        assert_model_allowed(_PREFIXED)

    # Commercial routing forces single allowlisted model and empty fallbacks
    monkeypatch.setenv("APP_ENV", "test")
    _commercial_env(monkeypatch, spend="bounded", extra={"AI_MODEL_FALLBACKS": "groq/llama-3.1-8b-instant"})
    routed = route_llm(LLMRouteRequest(task_type="customer_message", user_text="ciao"))
    assert routed.model == _PREFIXED
    assert routed.fallback_models == ()


def test_commercial_catalog_zdr_positive_and_negative_simulations(monkeypatch):
    _commercial_env(monkeypatch, spend="bounded")
    cfg = load_commercial_openrouter_config()
    messages = [{"role": "system", "content": "Sei un assistente."}, {"role": "user", "content": "Orari?"}]
    _, requests = _mock_eu_catalog(monkeypatch)
    route = verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 500)
    assert len(requests) == 3
    assert all(r.url.host == "eu.openrouter.ai" for r in requests)
    meta = route.metadata()
    expected_bound = compute_commercial_input_bound(messages)
    assert meta["max_prompt_tokens"] == expected_bound
    assert meta["max_completion_tokens"] == 500
    assert Decimal(meta["reserved_cost_usd"]) == (
        expected_bound * Decimal("0.00000020") + 500 * Decimal("0.00000080")
    )
    assert meta["data_region"] == "europe"
    assert meta["gateway"] == COMMERCIAL_GATEWAY
    assert meta["endpoint_id"] == _ENDPOINT_ID

    # Policy resolves cleanly to regional EU gateway with strict ZDR options
    policy = resolve_llm_client_policy(_PREFIXED)
    params = policy.client_params()
    assert params["base_url"] == COMMERCIAL_GATEWAY
    prov = params["additional_params"]["extra_body"]["provider"]
    assert prov["zdr"] is True
    assert prov["data_collection"] == "deny"
    assert prov["allow_fallbacks"] is False
    assert prov["only"] == [_UPSTREAM]

    # Public catalog shape: exact regional tag, no receipt UUID.
    data, _ = _mock_eu_catalog(monkeypatch)
    endpoint = data[f"/api/v1/models/{_MODEL}/endpoints"]["endpoints"][0]
    endpoint.pop("id")
    endpoint.pop("safety_retention")
    data["/api/v1/endpoints/zdr"][0].pop("id")
    assert verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 500).metadata()["endpoint_id"] == _ENDPOINT_ID
    data[f"/api/v1/models/{_MODEL}/endpoints"]["endpoints"].append(dict(endpoint))
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 500)

    # Negative: safety_retention=True -> fail-closed
    _mock_eu_catalog(monkeypatch, zdr_override={"safety_retention": True})
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 500)

    # Negative: price drift -> fail-closed
    _mock_eu_catalog(monkeypatch, row_override={"pricing": {"prompt": "0.00000021", "completion": "0.00000080", "request": "0"}})
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 500)

    # Negative: unauthorized extra supplement price -> fail-closed
    _mock_eu_catalog(monkeypatch, row_override={"pricing": {"prompt": "0.00000020", "completion": "0.00000080", "request": "0", "web_search": "0.01"}})
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 500)

    # Negative: endpoint_id mismatch -> fail-closed
    _mock_eu_catalog(monkeypatch, row_override={"id": "00000000-0000-4000-8000-000000000099"})
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 500)

    for override in ({"id": None}, {"endpoint_id": "unapproved"}):
        _mock_eu_catalog(monkeypatch, row_override=override)
        with pytest.raises(RuntimeError, match="could not be verified"):
            verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 500)

    # Negative: prompt exceeds bound -> fail-closed before any catalog network call
    _, reqs_big = _mock_eu_catalog(monkeypatch)
    with pytest.raises(RuntimeError, match="input token ceiling"):
        verify_commercial_dispatch(cfg, _SYNTH_KEY, [{"role": "user", "content": "x" * 9000}], 500)
    assert reqs_big == []


def test_preflight_and_startup_guard_coherence_for_commercial_bounded(monkeypatch):
    fernet_key = Fernet.generate_key().decode("ascii")
    base = {
        "APP_ENV": "production",
        "LAUNCH_PROFILE": "commercial_bootstrap",
        "SANDBOX_ONLY": "false",
        "LLM_COST_POLICY": "commercial_bounded",
        "MELPIS_AI_SPEND_MODE": "bounded",
        "AI_PROVIDER": "openrouter",
        "OPENROUTER_API_KEY": _SYNTH_KEY,
        "OPENROUTER_COMMERCIAL_GATEWAY": COMMERCIAL_GATEWAY,
        "OPENROUTER_COMMERCIAL_MODEL": _MODEL,
        "OPENROUTER_COMMERCIAL_UPSTREAM": _UPSTREAM,
        "OPENROUTER_COMMERCIAL_ENDPOINT_ID": _ENDPOINT_ID,
        "OPENROUTER_COMMERCIAL_PROMPT_PRICE_USD": "0.00000020",
        "OPENROUTER_COMMERCIAL_COMPLETION_PRICE_USD": "0.00000080",
        "OPENROUTER_COMMERCIAL_REQUEST_PRICE_USD": "0",
        "OPENROUTER_COMMERCIAL_MAX_PROMPT_TOKENS": "8000",
        "OPENROUTER_COMMERCIAL_MAX_COMPLETION_TOKENS": "1000",
        "OPENROUTER_COMMERCIAL_MAX_COST_USD": "0.01",
        "OPENROUTER_COMMERCIAL_REASONING_REQUIRED": "true",
        "MELPIS_AI_GLOBAL_USD": "1.00",
        "AI_MODEL": _PREFIXED,
        "AI_MODEL_FALLBACKS": "",
        "OPENROUTER_MODEL_FALLBACKS": "",
        "DATABASE_URL": "postgresql://app:s3cr3t@db.internal:5432/melpis?sslmode=require",
        "SUPABASE_URL": "https://projref12345.supabase.co",
        "SUPABASE_ANON_KEY": "anon-key-valid-value",
        "ENCRYPTION_KEY": fernet_key,
        "PUBLIC_APP_URL": "https://melpis.it",
        "CORS_ORIGINS": "https://melpis.it,https://app.melpis.it",
        "FRONTEND_URL": "https://app.melpis.it",
        "TRUSTED_PROXY_CIDRS": "172.30.0.2/32",
        "RATE_LIMIT_BACKEND": "redis",
        "REDIS_URL": "redis://valkey:6379/0",
        "AUTH_COOKIE_SECURE": "true",
        "META_APP_SECRET": "meta-secret-valid-123456",
        "META_VERIFY_TOKEN": "meta-verify-token-valid",
        "GOOGLE_CALENDAR_ENABLED": "false",
        "GOOGLE_CALENDAR_WORKER_ENABLED": "false",
        "GOOGLE_BUSINESS_ENABLED": "false",
        "STRIPE_SECRET_KEY": "sk_live_synthetic_valid_key_12345",
        "STRIPE_PUBLISHABLE_KEY": "pk_live_synthetic_valid_key_12345",
        "STRIPE_WEBHOOK_SECRET": "whsec_synthetic_valid_12345",
        "STRIPE_PRICE_STARTER": "price_starter_123456",
        "STRIPE_PRICE_PRO": "price_pro_123456",
        "STRIPE_PRICE_BUSINESS": "price_business_123456",
        "STRIPE_ANNUAL_PRICING_ENABLED": "false",
        "CADDY_SITE_MODE": "final",
        "MELPIS_API_IMAGE_REF": "ghcr.io/scontismaart/melpis-api@sha256:" + "a" * 64,
        "MELPIS_WEB_IMAGE_REF": "ghcr.io/scontismaart/melpis-web@sha256:" + "b" * 64,
        "LEGAL_ENTITY_NAME": "Melpis Test S.r.l.",
        "LEGAL_ENTITY_REGISTERED_OFFICE": "Via Roma 1, 20121 Milano",
        "LEGAL_ENTITY_VAT_NUMBER": "IT12345678901",
        "LEGAL_PRIVACY_CONTACT_EMAIL": "privacy@melpis.it",
        "LEGAL_FORUM": "Milano",
        "LEGAL_DOCUMENT_EFFECTIVE_DATE": "2026-12-18",
        "LEGAL_PUBLIC_DOCUMENTS_REVIEWED": "true",
        "LEGAL_PRIVACY_REVIEW_APPROVED": "true",
        "LEGAL_TERMS_REVIEW_APPROVED": "true",
        "LEGAL_DPA_REVIEW_APPROVED": "true",
        "LEGAL_PAYMENT_SUSPENSION_DAYS": "7",
        "LEGAL_ACCOUNT_TERMINATION_DAYS": "30",
    }
    flags = ("MELPIS_AI_REL_RUNTIME_V2", "MELPIS_AI_REL_GUARDRAILS_V2", "MELPIS_AI_REL_STRIP_EXTRACT_ENV")
    base.update(dict.fromkeys(flags, "1"))
    for flag in flags:
        assert any(flag in error for error in validate_preflight({**base, flag: "0"}))
    assert validate_preflight(base) == []

    # Off mode rejected with commercial_bounded
    bad_off = {**base, "MELPIS_AI_SPEND_MODE": "off"}
    assert any("MELPIS_AI_SPEND_MODE" in e for e in validate_preflight(bad_off))

    # Fallback models rejected with commercial_bounded
    bad_fb = {**base, "AI_MODEL_FALLBACKS": "groq/llama-3.1-8b-instant"}
    assert any("FALLBACKS" in e for e in validate_preflight(bad_fb))

    # Startup guard passes with valid commercial_bounded env and rejects off
    for k, v in base.items():
        monkeypatch.setenv(k, v)
    assert_production_safe()
    for flag in flags:
        monkeypatch.setenv(flag, "0")
        with pytest.raises(RuntimeError, match=flag):
            assert_production_safe()
        monkeypatch.setenv(flag, "1")

    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "off")
    with pytest.raises(RuntimeError, match="MELPIS_AI_SPEND_MODE"):
        assert_production_safe()


@pytest.mark.parametrize("model,upstream,expected", [
    ("openai/gpt-oss-20b", _UPSTREAM, False),
    ("openai/gpt-oss-120b", _UPSTREAM, False),
    ("openai/gpt-oss-120b", "other/region", True),
    ("other/model", _UPSTREAM, True),
])
def test_bedrock_stop_marker_scope(monkeypatch, model, upstream, expected):
    from types import SimpleNamespace
    from src.core.observed_llm import ObservedChatLLM

    _commercial_env(monkeypatch, extra={
        "OPENROUTER_COMMERCIAL_MODEL": model,
        "OPENROUTER_COMMERCIAL_UPSTREAM": upstream,
    })
    cfg = load_commercial_openrouter_config()
    policy = SimpleNamespace(paid_test=None, commercial_config=cfg)
    assert ObservedChatLLM.supports_stop_words(SimpleNamespace(_policy=policy)) is expected
