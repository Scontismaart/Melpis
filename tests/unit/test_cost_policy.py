import json

import httpx
import pytest

from src.core.cost_policy import assert_model_allowed, assert_openrouter_catalog_free


_SLUG = "vendor/model:free"
_MODEL = f"openrouter/{_SLUG}"
_PIN = "upstream/fp8"


@pytest.fixture
def catalogs(monkeypatch):
    row = {
        "tag": _PIN, "model_id": _SLUG, "provider_name": "Upstream",
        "pricing": {"prompt": "0", "completion": "0", "request": "0"},
        "status": 0, "supported_parameters": ["max_tokens", "temperature", "stop"],
    }
    data = {
        "/api/v1/models/user": [{
            "id": _SLUG, "canonical_slug": _SLUG,
            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "endpoints": ["/api/v1/chat/completions"], "pricing": row["pricing"].copy(),
        }],
        f"/api/v1/models/{_SLUG}/endpoints": {"id": _SLUG, "endpoints": [row]},
        "/api/v1/endpoints/zdr": [{**row, "pricing": row["pricing"].copy(), "safety_retention": False}],
    }
    requests = []
    real_client = httpx.Client

    def handle(request):
        requests.append(request)
        path = request.url.raw_path.decode("ascii")
        payload = data[path]
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, httpx.Response):
            return payload
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps({"data": payload}).encode()))

    def create_client(**kwargs):
        assert kwargs["verify"] is True
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("src.core.cost_policy.httpx.Client", create_client)
    return data, requests


@pytest.mark.parametrize("model", ["mistral/mistral-small-latest", "openai/gpt-4o-mini", "openrouter/auto", "cerebras/gpt-oss-120b", "unknown/model"])
def test_zero_budget_rejects_paid_or_unverified_provider(monkeypatch, model):
    monkeypatch.delenv("LLM_COST_POLICY", raising=False)
    monkeypatch.setenv("GROQ_FREE_ACCOUNT_CONFIRMED", "true")
    with pytest.raises(RuntimeError, match="Budget EUR 0"):
        assert_model_allowed(model)


def test_free_account_requires_explicit_confirmation(monkeypatch):
    monkeypatch.setenv("LLM_COST_POLICY", "free_only")
    monkeypatch.delenv("GROQ_FREE_ACCOUNT_CONFIRMED", raising=False)
    with pytest.raises(RuntimeError, match="FREE Groq"):
        assert_model_allowed("groq/openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_FREE_ACCOUNT_CONFIRMED", "true")
    assert_model_allowed("groq/openai/gpt-oss-20b")


def test_invalid_cost_policy_is_not_paid_opt_in(monkeypatch):
    monkeypatch.setenv("LLM_COST_POLICY", "typo")
    with pytest.raises(RuntimeError, match="non riconosciuta"):
        assert_model_allowed("mistral/mistral-small-latest")


def test_openrouter_catalog_free_model(monkeypatch, catalogs):
    monkeypatch.setenv("LLM_COST_POLICY", "free_only")
    assert_model_allowed(_MODEL)
    data, requests = catalogs
    data["/api/v1/models/user"][0]["reasoning"] = {"default_enabled": True}
    route = assert_openrouter_catalog_free(_MODEL, "dummy-key", _PIN)
    assert route.metadata() == {
        "model": _SLUG, "upstream": _PIN, "provider_name": "Upstream",
        "gateway": "https://openrouter.ai/api/v1", "max_cost_usd": "0",
        "reasoning_required": True,
    }
    route.require_parameters("stop")
    with pytest.raises(RuntimeError, match="non verificabile"):
        route.require_parameters("response_format")
    assert [request.url.raw_path.decode() for request in requests] == list(data)
    assert all(request.method == "GET" and request.url.host == "openrouter.ai" for request in requests)
    assert all(request.headers["Authorization"] == "Bearer dummy-key" for request in requests)


@pytest.mark.parametrize("pricing", [
    {"prompt": "0.1", "completion": "0", "request": "0"},
    {"prompt": "0", "completion": "0", "request": "0.00000000001"},
    {"prompt": "0", "completion": "0", "request": "0", "input_cache_write": "1"},
    {"prompt": "0", "completion": "0", "request": "NaN"},
    {"prompt": "0", "completion": "0", "request": False},
    {"prompt": "0", "completion": "0"},
    {"prompt": "0"},
])
def test_openrouter_catalog_rejects_cost_or_missing_price(catalogs, pricing):
    data, _ = catalogs
    data[f"/api/v1/models/{_SLUG}/endpoints"]["endpoints"][0]["pricing"] = pricing
    with pytest.raises(RuntimeError, match="non verificabile"):
        assert_openrouter_catalog_free(_MODEL, "dummy-key", _PIN)


@pytest.mark.parametrize("change", [
    "model_alias", "missing_chat", "wrong_model", "missing_endpoint", "sibling_pin",
    "wrong_provider", "wrong_tag", "missing_zdr", "safety_retention", "wrong_status",
    "incompatible_params", "nonzero_registry_price", "ambiguous_registry",
])
def test_openrouter_catalog_requires_the_same_eligible_endpoint(catalogs, change):
    data, _ = catalogs
    model = data["/api/v1/models/user"][0]
    endpoints = data[f"/api/v1/models/{_SLUG}/endpoints"]["endpoints"]
    registry = data["/api/v1/endpoints/zdr"]
    match change:
        case "model_alias":
            model["canonical_slug"] = "vendor/model-version"
        case "missing_chat":
            model["endpoints"] = ["/api/v1/decisions"]
        case "wrong_model":
            endpoints[0]["model_id"] = "vendor/model"
        case "missing_endpoint":
            endpoints.clear()
        case "sibling_pin":
            endpoints.append({**endpoints[0], "tag": f"{_PIN}/region"})
        case "wrong_provider":
            registry[0]["provider_name"] = "Unrelated"
        case "wrong_tag":
            registry[0]["tag"] = "upstream/other"
        case "missing_zdr":
            del registry[0]["safety_retention"]
        case "safety_retention":
            registry[0]["safety_retention"] = True
        case "wrong_status":
            endpoints[0]["status"] = -2
        case "incompatible_params":
            registry[0]["supported_parameters"] = ["temperature"]
        case "nonzero_registry_price":
            registry[0]["pricing"]["completion"] = "0.1"
        case "ambiguous_registry":
            registry.append(dict(registry[0]))
    with pytest.raises(RuntimeError, match="non verificabile"):
        assert_openrouter_catalog_free(_MODEL, "dummy-key", _PIN)


@pytest.mark.parametrize("unavailable", [
    httpx.ConnectError("offline"),
    httpx.Response(302, headers={"location": "https://outside.example.test/"}),
    httpx.Response(200, stream=httpx.ByteStream(b'{"data":[],"data":[]}')),
])
def test_openrouter_catalog_unavailable_or_ambiguous_blocks(catalogs, unavailable):
    data, requests = catalogs
    data["/api/v1/models/user"] = unavailable
    with pytest.raises(RuntimeError, match="non verificabile"):
        assert_openrouter_catalog_free(_MODEL, "dummy-key", _PIN)
    assert len(requests) == 1
