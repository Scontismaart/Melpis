import json
import uuid
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from pydantic import BaseModel

import src.core.observed_llm as observed_llm
from src.core.ai_providers import OPENROUTER_GATEWAY, PROVIDERS
from src.core.cost_policy import FreeOpenRouterRoute
from src.core.llm_client_policy import LLMClientPolicy
from src.core.observed_llm import ObservedChatLLM
from src.core.openrouter_paid_test import PaidOpenRouterRoute


class _PaidOutput(BaseModel):
    risposta: str
    richiede_umano: bool


@pytest.mark.parametrize("text", [
    "not-json",
    '{"risposta":"prima","risposta":"dopo","richiede_umano":false}',
    '{"risposta":"ok","richiede_umano":false,"conferma":true}',
    '{"risposta":"ok","richiede_umano":"false"}',
])
def test_paid_local_schema_rejects_malformed_ambiguous_or_coerced_output(text):
    with pytest.raises(observed_llm.ProviderAccountingError):
        observed_llm._content({"choices": [{"message": {"content": text}}]}, strict_model=_PaidOutput)


def test_paid_local_schema_accepts_only_the_expected_shape():
    text = '{"risposta":"Gli orari sono disponibili.","richiede_umano":false}'
    assert observed_llm._content(
        {"choices": [{"message": {"content": text}}]}, strict_model=_PaidOutput,
    ) == text


def test_experimental_transport_rejects_openrouter_response_cache_hit():
    llm = SimpleNamespace(_policy=SimpleNamespace(paid_test=SimpleNamespace(experimental=True)))
    response = httpx.Response(200, headers={"X-OpenRouter-Cache-Status": "HIT"})
    with pytest.raises(observed_llm.ProviderAccountingError, match="Cached provider response"):
        ObservedChatLLM._headers(llm, response)


@pytest.mark.parametrize("field", ["provider", "model", "region", "endpoint", "byok"])
def test_paid_post_cost_is_not_attributed_to_unproven_routing(field):
    route = PaidOpenRouterRoute("Amazon Bedrock", 2500, 1000, frozenset())
    payload = {
        "provider": "Amazon Bedrock", "model": route.model,
        "usage": {"is_byok": False, "cost": Decimal("0.02"), "prompt_tokens": 10,
                  "completion_tokens": 4, "total_tokens": 14,
                  "completion_tokens_details": {"reasoning_tokens": 1}},
    }
    if field == "provider":
        payload["provider"] = "Unexpected"
    elif field == "model":
        payload["model"] = "other/model"
    elif field == "region":
        payload["openrouter_metadata"] = {"data_region": "global"}
    elif field == "endpoint":
        payload["openrouter_metadata"] = {"endpoint_tag": "amazon-bedrock/us-east-1"}
    else:
        payload["usage"]["is_byok"] = True
    with pytest.raises(observed_llm.ProviderResponseVerificationError) as error:
        observed_llm._validate_provider_usage(payload, f"openrouter/{route.model}", route)
    assert error.value.provider_cost_usd is None


class _HttpAccountingSession:
    def __init__(self, provider):
        self.attempt = SimpleNamespace(provider=provider, attempt_id=uuid.uuid4())
        self.completed = []
        self.started = []

    def assert_http_admission(self):
        return None

    def bridge(self, callback, *args, **kwargs):
        return callback(*args, **kwargs)

    def begin(self, provider, model, reason, **binding):
        assert provider == self.attempt.provider
        self.started.append(binding)
        return self.attempt

    def mark_dispatching(self, attempt):
        assert attempt is self.attempt
        return True

    def record_provider_ids(self, attempt, **kwargs):
        assert attempt is self.attempt
        return True

    def finish(self, attempt, usage, latency_ms, **kwargs):
        assert attempt is self.attempt
        self.completed.append((attempt, usage, latency_ms, kwargs))
        return True

    def fail(self, *args, **kwargs):
        raise AssertionError("The mocked provider response should complete successfully")


@pytest.mark.parametrize(
    ("provider_name", "model", "response_model"),
    [
        ("groq", "groq/llama-3.1-8b-instant", "llama-3.1-8b-instant"),
        ("openrouter", "openrouter/vendor/model:free", "vendor/model:free"),
    ],
)
def test_effective_http_body_contains_provider_policy_and_attempt_correlation(
    monkeypatch, provider_name, model, response_model,
):
    monkeypatch.setattr(observed_llm, "assert_model_allowed", lambda _: None)
    monkeypatch.setattr(observed_llm, "ProviderAccountingContext", _HttpAccountingSession)
    session = _HttpAccountingSession(provider_name)
    captured = []
    route = FreeOpenRouterRoute(
        "vendor/model:free", "reviewed-upstream/region", "Synthetic Provider",
        OPENROUTER_GATEWAY, frozenset({"temperature", "max_tokens"}),
    ) if provider_name == "openrouter" else None
    monkeypatch.setattr(LLMClientPolicy, "verify_free_dispatch", lambda self: route)

    def capture(request):
        captured.append(json.loads(request.content))
        payload = {
            "id": "gen-transport-test-123",
            "model": response_model,
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }
        if route is not None:
            payload.update(provider=route.provider_name)
            payload["usage"].update(cost=0, is_byok=False)
        body = json.dumps(payload).encode("utf-8")
        return httpx.Response(
            200,
            stream=httpx.ByteStream(body),
            headers={"content-type": "application/json", "content-length": str(len(body))},
        )

    policy = LLMClientPolicy(
        provider=PROVIDERS[provider_name], model=model,
        api_key="offline-only-test-key", base_url=None,
        approved_upstream="reviewed-upstream/region" if provider_name == "openrouter" else None,
    )
    llm = ObservedChatLLM(
        policy=policy,
        session=session,
        timeout=2,
        sync_transport=httpx.MockTransport(capture),
    )

    assert llm.call("synthetic test prompt") == "ok"
    assert len(captured) == 1
    body = captured[0]
    assert body["user"] == str(session.attempt.attempt_id)
    assert session.completed and session.completed[0][0] is session.attempt
    if provider_name == "openrouter":
        assert body["provider"] == {
            "data_collection": "deny",
            "zdr": True,
            "allow_fallbacks": False,
            "only": ["reviewed-upstream/region"],
            "max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0},
            "require_parameters": True,
        }
        assert body["model"] == route.model
        assert session.started == [{"free_route": route, "openrouter_api_key": policy.api_key}]
        assert session.completed[0][1].provider_cost_usd == Decimal(0)
    else:
        assert "provider" not in body


@pytest.mark.parametrize("unsupported_stop", [False, True])
def test_openrouter_preflight_denial_prevents_admission_and_transport(monkeypatch, unsupported_stop):
    monkeypatch.setattr(observed_llm, "ProviderAccountingContext", _HttpAccountingSession)
    if unsupported_stop:
        route = FreeOpenRouterRoute(
            "vendor/model:free", "reviewed-upstream/region", "Synthetic Provider",
            OPENROUTER_GATEWAY, frozenset({"temperature", "max_tokens"}),
        )
        monkeypatch.setattr(LLMClientPolicy, "verify_free_dispatch", lambda self: route)
    else:
        def no_route(self):
            raise RuntimeError("offline catalog has no eligible route")
        monkeypatch.setattr(LLMClientPolicy, "verify_free_dispatch", no_route)
    session = _HttpAccountingSession("openrouter")

    def unexpected_transport(_request):
        pytest.fail("A rejected preflight cannot send an inference request")

    llm = ObservedChatLLM(
        policy=LLMClientPolicy(
            provider=PROVIDERS["openrouter"], model="openrouter/vendor/model:free",
            api_key="offline-only-test-key", base_url=None, approved_upstream="reviewed-upstream/region",
        ),
        session=session, sync_transport=httpx.MockTransport(unexpected_transport),
    )
    if unsupported_stop:
        llm.stop_sequences = ["synthetic stop"]
    with pytest.raises(observed_llm.ProviderAccountingError):
        llm.call("synthetic test prompt")
    assert session.started == []


@pytest.mark.parametrize(
    ("raw_price", "expected"),
    [(b"0", Decimal(0)), (b"0.125", Decimal("0.125")),
     (b"1e-128", Decimal("1e-128")), (b"null", None),
     (b'-1', None), (b'NaN', None), (b'1e400', None),
     (b'"0"', None), (b'true', None)],
)
def test_openrouter_response_cost_is_preserved_exactly_before_ledger_decision(raw_price, expected):
    route = FreeOpenRouterRoute(
        "vendor/model:free", "reviewed-upstream/region", "Synthetic Provider",
        OPENROUTER_GATEWAY, frozenset({"temperature", "max_tokens"}),
    )
    raw = (b'{"model":"vendor/model:free","provider":"Synthetic Provider",'
           b'"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5,"is_byok":false,"cost":'
           + raw_price + b'}}')
    if expected is None:
        with pytest.raises(observed_llm.ProviderResponseVerificationError):
            payload = observed_llm._decode_provider_response(raw)
            observed_llm._validate_provider_usage(payload, "openrouter/vendor/model:free", route)
    else:
        payload = observed_llm._decode_provider_response(raw)
        _, usage = observed_llm._validate_provider_usage(payload, "openrouter/vendor/model:free", route)
        assert usage.provider_cost_usd == expected


def test_openrouter_positive_cost_survives_incompatible_usage_for_uncertain_observation():
    route = FreeOpenRouterRoute(
        "vendor/model:free", "reviewed-upstream/region", "Synthetic Provider",
        OPENROUTER_GATEWAY, frozenset({"temperature", "max_tokens"}),
    )
    raw = (b'{"model":"vendor/model:free","provider":"Synthetic Provider",'
           b'"usage":{"prompt_tokens":3,"cost":0.125}}')
    with pytest.raises(observed_llm.ProviderResponseVerificationError) as error:
        payload = observed_llm._decode_provider_response(raw)
        observed_llm._validate_provider_usage(payload, "openrouter/vendor/model:free", route)
    assert error.value.provider_cost_usd == Decimal("0.125")


@pytest.mark.parametrize("byok", [None, True, 0, "false"])
def test_openrouter_free_usage_requires_explicit_shared_billing(byok):
    route = FreeOpenRouterRoute(
        "vendor/model:free", "reviewed-upstream/region", "Synthetic Provider",
        OPENROUTER_GATEWAY, frozenset({"temperature", "max_tokens"}),
    )
    payload = {
        "model": route.model, "provider": route.provider_name,
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "cost": 0},
    }
    if byok is not None:
        payload["usage"]["is_byok"] = byok
    with pytest.raises(observed_llm.ProviderResponseVerificationError):
        observed_llm._validate_provider_usage(payload, "openrouter/vendor/model:free", route)
