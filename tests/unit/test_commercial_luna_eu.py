"""Offline unit tests for openai/gpt-6-luna on OpenRouter azure/eu commercial profile.

Uses the exact live eu.openrouter.ai catalog & receipt shapes observed on 2026-12-23/24.
Zero network calls, zero live credentials.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

import src.core.observed_llm as observed_llm
from src.core.commercial_ai_profile import (
    COMMERCIAL_GATEWAY,
    compute_commercial_input_bound,
    load_commercial_openrouter_config,
    verify_commercial_dispatch,
)
from src.core.llm_client_policy import resolve_llm_client_policy
from src.core.llm_routing import stima_costo_eur
from src.core.observed_llm import ObservedChatLLM
from src.core.provider_evidence import openrouter_key_binding, verified_commercial_route
from src.core.provider_recovery import (
    ProviderReconciliationUnavailable,
    verify_openrouter_generation,
)

_MODEL = "openai/gpt-6-luna"
_PREFIXED = f"openrouter/{_MODEL}"
_CANONICAL_SLUG = "openai/gpt-6-luna-20260922"
_UPSTREAM = "azure/eu"
_ENDPOINT_ID = "8478f084-c643-4a9a-bf17-d00c08ae376a"
_SYNTH_KEY = "synthetic-openrouter-luna-eu-commercial-key-0123456789"
_HTTP_CLIENT = httpx.Client


def _luna_env(monkeypatch, *, extra=None):
    values = {
        "LLM_COST_POLICY": "commercial_bounded",
        "MELPIS_AI_SPEND_MODE": "bounded",
        "AI_PROVIDER": "openrouter",
        "OPENROUTER_API_KEY": _SYNTH_KEY,
        "OPENROUTER_COMMERCIAL_GATEWAY": COMMERCIAL_GATEWAY,
        "OPENROUTER_COMMERCIAL_MODEL": _MODEL,
        "OPENROUTER_COMMERCIAL_CANONICAL_SLUG": _CANONICAL_SLUG,
        "OPENROUTER_COMMERCIAL_UPSTREAM": _UPSTREAM,
        "OPENROUTER_COMMERCIAL_ENDPOINT_ID": _ENDPOINT_ID,
        "OPENROUTER_COMMERCIAL_PROMPT_PRICE_USD": "0.00000012",
        "OPENROUTER_COMMERCIAL_COMPLETION_PRICE_USD": "0.0000006",
        "OPENROUTER_COMMERCIAL_CACHE_WRITE_PRICE_USD": "0.00000015",
        "OPENROUTER_COMMERCIAL_REQUEST_PRICE_USD": "0",
        "OPENROUTER_COMMERCIAL_ALLOW_UNUSED_WEB_SEARCH_PRICE": "true",
        "OPENROUTER_COMMERCIAL_REASONING_EFFORT": "low",
        "OPENROUTER_COMMERCIAL_MAX_PROMPT_TOKENS": "16000",
        "OPENROUTER_COMMERCIAL_MAX_COMPLETION_TOKENS": "1000",
        "OPENROUTER_COMMERCIAL_MAX_COST_USD": "0.02",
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


def _mock_luna_catalog(monkeypatch, *, pricing_override=None, slug_override=None):
    pricing = {
        "prompt": "0.00000012",
        "completion": "0.0000006",
        "web_search": "0.01",
        "input_cache_read": "0.000000012",
        "input_cache_write": "0.00000015",
        "discount": 0,
        "overrides": [
            {
                "min_prompt_tokens": 272000,
                "prompt": "0.00000024",
                "completion": "0.0000009",
                "input_cache_read": "0.000000024",
                "input_cache_write": "0.0000003",
            }
        ],
    }
    if pricing_override:
        pricing.update(pricing_override)
    ep_row = {
        "name": "Azure | openai/gpt-6-luna-20260922",
        "model_id": _MODEL,
        "provider_name": "Azure",
        "tag": _UPSTREAM,
        "pricing": pricing,
        "status": 0,
        "service_tier": None,
        "safety_retention": False,
        "supported_parameters": [
            "reasoning",
            "include_reasoning",
            "max_completion_tokens",
            "tools",
            "tool_choice",
            "seed",
            "response_format",
            "structured_outputs",
            "verbosity",
            "reasoning_effort",
        ],
    }
    data = {
        "/api/v1/models/user": [{
            "id": _MODEL,
            "canonical_slug": slug_override if slug_override is not None else _CANONICAL_SLUG,
            "architecture": {"input_modalities": ["file", "image", "text"], "output_modalities": ["text"]},
            "endpoints": ["/api/v1/chat/completions", "/api/v1/responses"],
            "pricing": dict(pricing),
        }],
        f"/api/v1/models/{_MODEL}/endpoints": {"id": _MODEL, "endpoints": [ep_row]},
        "/api/v1/endpoints/zdr": [dict(ep_row)],
    }

    def handle(request):
        assert request.url.host == "eu.openrouter.ai"
        path = request.url.raw_path.decode("ascii")
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps({"data": data[path]}).encode()))

    def create_client(**kwargs):
        return _HTTP_CLIENT(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("src.core.commercial_ai_profile.httpx.Client", create_client)
    return data


def test_luna_eu_catalog_verification_and_cache_write_reserve(monkeypatch):
    _luna_env(monkeypatch)
    _mock_luna_catalog(monkeypatch)
    cfg = load_commercial_openrouter_config()
    messages = [{"role": "system", "content": "Assistente Melpis."}, {"role": "user", "content": "Orari?"}]
    route = verify_commercial_dispatch(cfg, _SYNTH_KEY, messages, 1000)

    expected_bound = compute_commercial_input_bound(messages)
    expected_reserve = expected_bound * Decimal("0.00000015") + 1000 * Decimal("0.0000006")
    assert route.reserved_cost_usd() == expected_reserve

    meta = route.metadata()
    assert meta["canonical_slug"] == _CANONICAL_SLUG
    assert meta["cache_write_price_usd"] == "0.00000015"
    assert meta["reserved_cost_usd"] == format(expected_reserve, "f")

    attempt_id = uuid.uuid4()
    stored = {**meta, "key_binding": openrouter_key_binding(_SYNTH_KEY, attempt_id)}
    assert verified_commercial_route({
        "provider": "openrouter",
        "requested_model": _PREFIXED,
        "openrouter_commercial_route": stored,
    }) == stored


def test_luna_eu_observed_llm_parameters_and_receipt(monkeypatch):
    _luna_env(monkeypatch)
    _mock_luna_catalog(monkeypatch)

    class _FakeSession:
        def assert_http_admission(self):
            return None

    monkeypatch.setattr(observed_llm, "ProviderAccountingContext", _FakeSession)
    policy = resolve_llm_client_policy(_PREFIXED)
    llm = ObservedChatLLM(policy=policy, session=_FakeSession(), max_tokens=1000, temperature=0.2)
    assert llm.supports_stop_words() is False

    url, headers, encoded, route = llm._parameters(
        [{"role": "user", "content": "Siete aperti domenica? " * 110}], None, None, None
    )
    body = json.loads(encoded)
    assert url == f"{COMMERCIAL_GATEWAY}/chat/completions"
    assert body["max_completion_tokens"] == 1000
    assert "max_tokens" not in body
    assert "temperature" not in body
    assert "stop" not in body
    assert body["reasoning"] == {"effort": "low", "exclude": True}
    assert headers["X-OpenRouter-Metadata"] == "enabled"

    # Real OpenRouter receipt shape (dated canonical slug, cache_discount, zero web search)
    attempt_id = uuid.uuid4()
    now = datetime(2026, 12, 23, 11, 42, 1, tzinfo=timezone.utc)
    meta = route.metadata()
    stored = {**meta, "key_binding": openrouter_key_binding(_SYNTH_KEY, attempt_id)}
    receipt = {
        "data": {
            "id": "gen-1798026121-v2AaS4RVzfbTcYFKDrJa",
            "model": _CANONICAL_SLUG,
            "provider_name": "Azure",
            "data_region": "europe",
            "external_user": str(attempt_id),
            "request_id": "req-1798026121-MWaQ0bIqM9Wcq6gjMT2g",
            "created_at": "2026-12-23T11:42:00.946000000Z",
            "finish_reason": "stop",
            "cancelled": False,
            "is_byok": False,
            "service_tier": "default",
            "response_cache_source_id": None,
            "web_search_engine": None,
            "num_search_results": None,
            "cache_discount": -8.001e-05,
            "native_tokens_prompt": 2670,
            "native_tokens_completion": 51,
            "native_tokens_reasoning": 0,
            "total_cost": 0.00043101,
            "latency": 942,
            "provider_responses": [{
                "endpoint_id": _ENDPOINT_ID,
                "id": "a56ba822-6d2b-472e-8923-921e839bdef5",
                "is_byok": False,
                "latency": 235,
                "model_permaslug": _CANONICAL_SLUG,
                "provider_name": "Azure",
                "status": 200,
            }],
        }
    }
    verified = verify_openrouter_generation(
        json.dumps(receipt).encode(),
        generation_id="gen-1798026121-v2AaS4RVzfbTcYFKDrJa",
        attempt_id=attempt_id,
        requested_model=_PREFIXED,
        attempt_created_at=now,
        expected_request_id="req-1798026121-MWaQ0bIqM9Wcq6gjMT2g",
        commercial_route=stored,
    )
    assert verified.actual_model == _CANONICAL_SLUG
    assert verified.provider_cost_usd == "0.00043101"

    # Negative: web_search_engine non-null must fail closed
    bad_ws = json.loads(json.dumps(receipt))
    bad_ws["data"]["web_search_engine"] = "native"
    with pytest.raises(ProviderReconciliationUnavailable):
        verify_openrouter_generation(
            json.dumps(bad_ws).encode(),
            generation_id="gen-1798026121-v2AaS4RVzfbTcYFKDrJa",
            attempt_id=attempt_id,
            requested_model=_PREFIXED,
            attempt_created_at=now,
            expected_request_id="req-1798026121-MWaQ0bIqM9Wcq6gjMT2g",
            commercial_route=stored,
        )

    # Negative: num_search_results > 0 must fail closed
    bad_nsr = json.loads(json.dumps(receipt))
    bad_nsr["data"]["num_search_results"] = 2
    with pytest.raises(ProviderReconciliationUnavailable):
        verify_openrouter_generation(
            json.dumps(bad_nsr).encode(),
            generation_id="gen-1798026121-v2AaS4RVzfbTcYFKDrJa",
            attempt_id=attempt_id,
            requested_model=_PREFIXED,
            attempt_created_at=now,
            expected_request_id="req-1798026121-MWaQ0bIqM9Wcq6gjMT2g",
            commercial_route=stored,
        )


def test_luna_eu_fail_closed_pricing_and_slug_checks(monkeypatch):
    messages = [{"role": "user", "content": "Ciao"}]

    # 1. Reachable override (min_prompt_tokens <= max_prompt_tokens)
    _luna_env(monkeypatch)
    _mock_luna_catalog(monkeypatch, pricing_override={"overrides": [{"min_prompt_tokens": 16000}]})
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(load_commercial_openrouter_config(), _SYNTH_KEY, messages, 1000)

    # 2. web_search rejected when flag is false
    _luna_env(monkeypatch, extra={"OPENROUTER_COMMERCIAL_ALLOW_UNUSED_WEB_SEARCH_PRICE": "false"})
    _mock_luna_catalog(monkeypatch)
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(load_commercial_openrouter_config(), _SYNTH_KEY, messages, 1000)

    # 3. input_cache_write drift rejected
    _luna_env(monkeypatch)
    _mock_luna_catalog(monkeypatch, pricing_override={"input_cache_write": "0.00000016"})
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(load_commercial_openrouter_config(), _SYNTH_KEY, messages, 1000)

    # 4. canonical_slug mismatch rejected
    _luna_env(monkeypatch)
    _mock_luna_catalog(monkeypatch, slug_override="openai/gpt-6-luna-20990101")
    with pytest.raises(RuntimeError, match="could not be verified"):
        verify_commercial_dispatch(load_commercial_openrouter_config(), _SYNTH_KEY, messages, 1000)


def test_stima_costo_eur_supports_gpt_6_luna():
    est = stima_costo_eur(_PREFIXED, 2000, 100)
    assert est is not None and est > 0
