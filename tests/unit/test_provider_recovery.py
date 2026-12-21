import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import src.core.provider_recovery as recovery
from src.core.openrouter_recovery_models import (
    recovery_model_matches,
    reviewed_recovery_binding,
)
from src.core.provider_accounting import provider_model_matches

_REQUESTED_RECOVERY_MODEL = "openrouter/xingchen-agi/xing4.0-29b-a4b:free"
_DATED_RECOVERY_MODEL = "xingchen-agi/xing4.0-29b-a4b-20261015:free"


def _real_generation_receipt(attempt_id):
    """Sanitized observed OpenRouter generation receipt from the saved evidence."""
    return {"data": {
        "id": "gen-1792904518-LbF8HxcU9yIuXRy1nHIs",
        "external_user": str(attempt_id),
        "model": _DATED_RECOVERY_MODEL,
        "request_id": "req-1792904518-bt1AjazMADAqQPlJI5qD",
        "native_tokens_prompt": 17,
        "native_tokens_completion": 32,
        "total_cost": Decimal("0"),
        "latency": Decimal("1513"),
        "created_at": "2026-10-25T05:01:58.566Z",
        "finish_reason": "length",
    }}


_OBSERVED_LEASE_START = datetime.fromisoformat("2026-10-25T05:01:56.492083+00:00")
_ORIGINAL_ATTEMPT_CREATED_AT = datetime.fromisoformat("2026-10-25T05:01:57.617982+00:00")
_CATALOG_EVIDENCE = (
    Path(__file__).resolve().parents[2]
    / "docs" / "operations" / "evidence" / "openrouter-xing-canonical-20261025.json"
)


def test_catalog_evidence_sha256_matches_git_canonical_lf_bytes():
    canonical_bytes = _CATALOG_EVIDENCE.read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(canonical_bytes).hexdigest() == (
        "94d4db5f5a64d03c63dd64258047f94549284e6b30ce917e667a315cf1a2372e"
    )


class _StreamingResponse:
    def __init__(self, body, *, status=200, headers=None):
        self.body = body
        self.status_code = status
        self.headers = {"content-encoding": "identity", **(headers or {})}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def aiter_raw(self):
        yield self.body


class _Client:
    calls = []
    response = None
    response_sequence = None
    options = None

    def __init__(self, **options):
        type(self).options = options

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def stream(self, method, url, *, params, headers):
        type(self).calls.append((method, url, params, headers))
        if type(self).response_sequence is not None:
            return type(self).response_sequence.pop(0)
        return type(self).response


@pytest.mark.asyncio
async def test_openrouter_generation_fetch_uses_fixed_authenticated_get(monkeypatch):
    _Client.calls = []
    _Client.response_sequence = None
    body = b'{"data":{"id":"gen-test-safe-001"}}'
    _Client.response = _StreamingResponse(
        body, headers={"content-length": str(len(body))},
    )
    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)

    payload = await recovery.fetch_openrouter_generation(
        "synthetic-test-key-not-a-secret", "gen-test-safe-001",
    )

    assert json.loads(payload) == {"data": {"id": "gen-test-safe-001"}}
    assert _Client.options["trust_env"] is False
    assert _Client.options["follow_redirects"] is False
    assert _Client.options["verify"] is True
    assert _Client.options["timeout"].connect == 3.0
    assert _Client.options["timeout"].read == 8.0
    assert _Client.calls == [(
        "GET", "https://openrouter.ai/api/v1/generation",
        {"id": "gen-test-safe-001"},
        {"Authorization": "Bearer synthetic-test-key-not-a-secret",
         "Accept-Encoding": "identity"},
    )]


@pytest.mark.asyncio
async def test_openrouter_generation_fetch_retries_404_until_metadata_is_visible(monkeypatch):
    _Client.calls = []
    _Client.response_sequence = [
        _StreamingResponse(b"ignored", status=404),
        _StreamingResponse(b"ignored", status=404),
        _StreamingResponse(b'{"data":{"id":"gen-test-safe-002"}}', status=200),
    ]
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(recovery.asyncio, "sleep", record_sleep)

    payload = await recovery.fetch_openrouter_generation(
        "synthetic-test-key-not-a-secret", "gen-test-safe-002",
    )

    assert json.loads(payload) == {"data": {"id": "gen-test-safe-002"}}
    assert len(_Client.calls) == 3
    assert sleeps == [0.5, 1.0]
    assert all(call == _Client.calls[0] for call in _Client.calls)


@pytest.mark.asyncio
async def test_openrouter_generation_fetch_keeps_persistent_404_unavailable(monkeypatch):
    _Client.calls = []
    _Client.response_sequence = [
        _StreamingResponse(b"ignored", status=404)
        for _ in range(len(recovery._GENERATION_LOOKUP_RETRY_DELAYS) + 1)
    ]
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(recovery.asyncio, "sleep", record_sleep)

    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        await recovery.fetch_openrouter_generation(
            "synthetic-test-key-not-a-secret", "gen-test-safe-003",
        )

    assert len(_Client.calls) == len(recovery._GENERATION_LOOKUP_RETRY_DELAYS) + 1
    assert sleeps == list(recovery._GENERATION_LOOKUP_RETRY_DELAYS)


@pytest.mark.asyncio
async def test_openrouter_generation_fetch_enforces_global_retry_deadline(monkeypatch):
    _Client.calls = []
    _Client.response_sequence = [
        _StreamingResponse(b"ignored", status=404),
        _StreamingResponse(b'{"data":{"id":"gen-test-safe-004"}}', status=200),
    ]
    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(recovery, "_GENERATION_LOOKUP_RETRY_DELAYS", (1.0,))
    monkeypatch.setattr(recovery, "_GENERATION_LOOKUP_TIMEOUT_SECONDS", 0.01)

    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        await recovery.fetch_openrouter_generation(
            "synthetic-test-key-not-a-secret", "gen-test-safe-004",
        )

    assert len(_Client.calls) == 1


@pytest.mark.asyncio
async def test_openrouter_generation_fetch_propagates_task_cancellation(monkeypatch):
    _Client.calls = []
    _Client.response_sequence = [_StreamingResponse(b"ignored", status=404)]
    waiting_for_backoff = asyncio.Event()

    async def wait_until_cancelled(_delay):
        waiting_for_backoff.set()
        await asyncio.Future()

    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(recovery.asyncio, "sleep", wait_until_cancelled)
    task = asyncio.create_task(recovery.fetch_openrouter_generation(
        "synthetic-test-key-not-a-secret", "gen-test-safe-005",
    ))

    await waiting_for_backoff.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(_Client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 402, 403, 429, 500, 503])
async def test_openrouter_generation_fetch_does_not_retry_other_http_errors(
    monkeypatch, status,
):
    _Client.calls = []
    _Client.response_sequence = [_StreamingResponse(b"ignored", status=status)]
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(recovery.asyncio, "sleep", record_sleep)

    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        await recovery.fetch_openrouter_generation(
            "synthetic-test-key-not-a-secret", "gen-test-safe-006",
        )

    assert len(_Client.calls) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_openrouter_generation_fetch_rejects_oversized_response(monkeypatch):
    _Client.response_sequence = None
    _Client.response = _StreamingResponse(b"x" * (recovery._MAX_BODY + 1))
    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        await recovery.fetch_openrouter_generation(
            "synthetic-test-key-not-a-secret", "gen-test-safe-005",
        )


def test_generation_verifier_never_falls_back_to_normalized_token_counts():
    attempt_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc)
    payload = {"data": {
        "id": "gen-test-safe-004", "external_user": str(attempt_id),
        "model": "xingchen-agi/xing4.0-29b-a4b:free",
        "created_at": created_at.isoformat(), "finish_reason": "stop",
        "tokens_prompt": 10, "tokens_completion": 5,
        "latency": 0.2, "total_cost": 0.0,
    }}

    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(
            payload, generation_id="gen-test-safe-004", attempt_id=attempt_id,
            requested_model="openrouter/xingchen-agi/xing4.0-29b-a4b:free",
            attempt_created_at=created_at, expected_request_id=None,
        )


def test_generation_verifier_preserves_provider_cost_decimal_exactly():
    attempt_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc)
    raw = (
        '{"data":{"id":"gen-test-precision-001","external_user":"'
        + str(attempt_id)
        + '","model":"xingchen-agi/xing4.0-29b-a4b","created_at":"'
        + created_at.isoformat()
        + '","finish_reason":"stop","native_tokens_prompt":10,'
        '"native_tokens_completion":5,"latency":0.42,'
        '"total_cost":0.123456789012345678901}}'
    ).encode()

    evidence = recovery.verify_openrouter_generation(
        raw, generation_id="gen-test-precision-001", attempt_id=attempt_id,
        requested_model="openrouter/xingchen-agi/xing4.0-29b-a4b",
        attempt_created_at=created_at, expected_request_id=None,
    )

    assert evidence.provider_cost_usd == "0.123456789012345678901"


def test_generation_verifier_rejects_unbounded_provider_cost():
    attempt_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc)
    raw = (
        '{"data":{"id":"gen-test-cost-bound-001","external_user":"'
        + str(attempt_id)
        + '","model":"xingchen-agi/xing4.0-29b-a4b:free","created_at":"'
        + created_at.isoformat()
        + '","finish_reason":"stop","native_tokens_prompt":10,'
        '"native_tokens_completion":5,"latency":0.42,"total_cost":1e999999}}'
    ).encode()

    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(
            raw, generation_id="gen-test-cost-bound-001", attempt_id=attempt_id,
            requested_model="openrouter/xingchen-agi/xing4.0-29b-a4b:free",
            attempt_created_at=created_at, expected_request_id=None,
        )


def test_reviewed_recovery_model_requires_the_exact_zero_cost_binding():
    binding = reviewed_recovery_binding(
        _REQUESTED_RECOVERY_MODEL, _DATED_RECOVERY_MODEL, Decimal("0"),
    )
    assert binding == {
        "model_binding_source": "openrouter_public_catalog_20261025",
        "model_binding_sha256": "94d4db5f5a64d03c63dd64258047f94549284e6b30ce917e667a315cf1a2372e",
        "pricing_source": "openrouter_generation_receipt_zero_cost",
        "pricing_model": _DATED_RECOVERY_MODEL,
    }
    assert recovery_model_matches(_REQUESTED_RECOVERY_MODEL, _DATED_RECOVERY_MODEL, "0")

    for requested, actual in (
        (_REQUESTED_RECOVERY_MODEL, "xingchen-agi/xing4.0-29b-a4b-20261016:free"),
        ("groq/xingchen-agi/xing4.0-29b-a4b:free", _DATED_RECOVERY_MODEL),
        ("openrouter/xingchen-agi/xing4.0-29b-a4b", _DATED_RECOVERY_MODEL),
        (_REQUESTED_RECOVERY_MODEL, "xingchen-agi/xing4.0-29b-a4b-20261015"),
    ):
        assert reviewed_recovery_binding(requested, actual, "0") is None
        assert recovery_model_matches(requested, actual, "0") is provider_model_matches(requested, actual)

    # The old generic matcher still accepts its established bare canonical
    # identity; it must not be mistaken for the reviewed dated recovery binding.
    assert reviewed_recovery_binding(
        _REQUESTED_RECOVERY_MODEL, "xingchen-agi/xing4.0-29b-a4b:free", "0",
    ) is None
    assert provider_model_matches(
        _REQUESTED_RECOVERY_MODEL, "xingchen-agi/xing4.0-29b-a4b:free",
    ) is True

    for cost in ("0.0001", "-1", "NaN", "Infinity", True, 0.0, None):
        assert reviewed_recovery_binding(
            _REQUESTED_RECOVERY_MODEL, _DATED_RECOVERY_MODEL, cost,
        ) is None


def test_generation_verifier_accepts_observed_dated_zero_cost_receipt():
    attempt_id = uuid.UUID("ec7beef8-fecf-4c2f-9ad0-61656530da75")
    receipt = _real_generation_receipt(attempt_id)
    assert _OBSERVED_LEASE_START < _ORIGINAL_ATTEMPT_CREATED_AT
    evidence = recovery.verify_openrouter_generation(
        receipt,
        generation_id=receipt["data"]["id"],
        attempt_id=attempt_id,
        requested_model=_REQUESTED_RECOVERY_MODEL,
        # This is the readonly observed original attempt creation time. The
        # observed lease_start is an earlier lower bound, not its substitute.
        attempt_created_at=_ORIGINAL_ATTEMPT_CREATED_AT,
        expected_request_id=None,
    )

    assert evidence.actual_model == _DATED_RECOVERY_MODEL
    assert evidence.generation_id == receipt["data"]["id"]
    assert evidence.request_id == receipt["data"]["request_id"]
    assert (evidence.prompt_tokens, evidence.completion_tokens, evidence.total_tokens) == (17, 32, 49)
    assert evidence.provider_cost_usd == "0"
    assert evidence.latency_ms == 1513
    assert evidence.created_at.isoformat() == "2026-10-25T05:01:58.566000+00:00"


@pytest.mark.parametrize("changes", [
    {"model": "xingchen-agi/xing4.0-29b-a4b-20261016:free"},
    {"model": "xingchen-agi/xing4.0-29b-a4b-20261015"},
    {"total_cost": Decimal("0.0001")},
    {"native_tokens_prompt": None},
    {"external_user": "a-different-attempt"},
])
def test_generation_verifier_rejects_unreviewed_recovery_receipts(changes):
    attempt_id = uuid.UUID("ec7beef8-fecf-4c2f-9ad0-61656530da75")
    receipt = _real_generation_receipt(attempt_id)
    receipt["data"].update(changes)

    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(
            receipt,
            generation_id=receipt["data"]["id"],
            attempt_id=attempt_id,
            requested_model=_REQUESTED_RECOVERY_MODEL,
            attempt_created_at=_ORIGINAL_ATTEMPT_CREATED_AT,
            expected_request_id=None,
        )


def test_generic_provider_model_matching_remains_unchanged():
    assert provider_model_matches(
        "openrouter/xingchen-agi/xing4.0-29b-a4b:free",
        "xingchen-agi/xing4.0-29b-a4b:free",
    ) is True
    assert provider_model_matches(
        _REQUESTED_RECOVERY_MODEL, _DATED_RECOVERY_MODEL,
    ) is False


def _bound_receipt():
    attempt_id = uuid.uuid4()
    receipt = _real_generation_receipt(attempt_id)
    receipt["data"].update(provider_name="Synthetic Upstream", native_tokens_reasoning=7, is_byok=False)
    route = {
        "model": _DATED_RECOVERY_MODEL,
        "upstream": "example/fp8",
        "provider_name": "Synthetic Upstream",
        "gateway": "https://openrouter.ai/api/v1",
        "max_cost_usd": "0",
        "key_binding": "a" * 64,
        "reasoning_required": True,
    }
    options = dict(generation_id=receipt["data"]["id"], attempt_id=attempt_id,
                   requested_model="openrouter/" + route["model"],
                   attempt_created_at=_ORIGINAL_ATTEMPT_CREATED_AT,
                   expected_request_id=receipt["data"]["request_id"], free_route=route)
    return receipt, options


def test_bound_receipt_accepts_exact_zero_without_adding_reasoning_twice():
    receipt, options = _bound_receipt()
    evidence = recovery.verify_openrouter_generation(receipt, **options)
    assert evidence.provider_cost_usd == "0"
    assert evidence.provider_name == "Synthetic Upstream"
    assert evidence.reasoning_tokens == 7
    assert evidence.total_tokens == 49


@pytest.mark.parametrize("value", [Decimal("0.125"), Decimal("1e-120")])
def test_free_cost_conflict_carries_only_correlated_evidence(value):
    receipt, options = _bound_receipt()
    receipt["data"]["total_cost"] = value
    del receipt["data"]["native_tokens_completion"]
    with pytest.raises(recovery.OpenRouterCostConflict) as error:
        recovery.verify_openrouter_generation(receipt, **options)
    assert Decimal(error.value.evidence.provider_cost_usd) == value
    assert error.value.evidence.route_binding == tuple(sorted(options["free_route"].items()))
    assert not recovery.is_verified_openrouter_generation(error.value.evidence)


@pytest.mark.parametrize("value", [None, Decimal("-0.125"), Decimal("Infinity"), Decimal("NaN"), "0", True])
def test_bound_receipt_refuses_invalid_or_missing_cost(value):
    receipt, options = _bound_receipt()
    receipt["data"]["total_cost"] = value
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(receipt, **options)


@pytest.mark.parametrize(("field", "value"), [
    ("provider_name", "Different Upstream"), ("provider_name", None),
    ("native_tokens_reasoning", None), ("native_tokens_reasoning", -1),
    ("native_tokens_reasoning", 33), ("native_tokens_reasoning", True),
    ("native_tokens_total", 48), ("data_region", "eu"), ("is_byok", True),
])
def test_bound_receipt_refuses_unproven_route_or_metrics(field, value):
    receipt, options = _bound_receipt()
    receipt["data"][field] = value
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(receipt, **options)


@pytest.mark.parametrize("extra", [
    b'"total_cost":1,"total_cost":0,',
    b'"total_cost":0,"unknown":{"a":1,"a":2},',
    b'"total_cost":NaN,',
    b'"total_cost":Infinity,',
    b'"total_cost":01,',
])
def test_wire_receipt_refuses_ambiguous_or_invalid_json(extra):
    receipt, options = _bound_receipt()
    del receipt["data"]["total_cost"]
    receipt["data"]["latency"] = 1513
    wire = json.dumps(receipt).encode().replace(b'{"data": {', b'{"data": {' + extra, 1)
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(wire, **options)


@pytest.fixture
def paid_receipt():
    from src.core.openrouter_paid_test import PaidOpenRouterRoute

    attempt_id = uuid.uuid4()
    created = datetime(2026, 12, 5, tzinfo=timezone.utc)
    route = PaidOpenRouterRoute("Amazon Bedrock", 10_000, 1000, frozenset()).metadata()
    route.update(key_binding="a" * 64, workspace_id="fixture-workspace",
                 run_id=str(uuid.uuid4()), owner_auth_user_id=str(uuid.uuid4()))
    data = {
        "id": "gen-test-paid-001", "request_id": "req-test-paid-001",
        "external_user": str(attempt_id), "model": route["model"], "data_region": "europe",
        "is_byok": False, "provider_name": route["provider_name"], "endpoint_tag": route["upstream"],
        "native_tokens_prompt": 10, "native_tokens_completion": 4, "native_tokens_reasoning": 1,
        "total_cost": Decimal("0.00000460"), "latency": 27, "finish_reason": "stop",
        "created_at": created.isoformat(),
    }
    return data, dict(generation_id=data["id"], attempt_id=attempt_id,
                      requested_model="openrouter/" + route["model"], attempt_created_at=created,
                      expected_request_id=data["request_id"], paid_route=route)


def test_paid_receipt_preserves_exact_usd_and_native_reasoning(paid_receipt):
    data, options = paid_receipt
    result = recovery.verify_openrouter_generation({"data": data}, **options)
    assert result.provider_cost_usd == "0.00000460"
    assert result.route_binding == tuple(sorted(options["paid_route"].items()))
    assert (result.prompt_tokens, result.completion_tokens, result.total_tokens, result.reasoning_tokens) == (10, 4, 14, 1)


def test_paid_receipt_at_reserved_limit(paid_receipt):
    data, options = paid_receipt
    data.update(native_tokens_prompt=10_000, native_tokens_completion=1_000,
                native_tokens_reasoning=1_000, total_cost=Decimal("0.00250"))
    result = recovery.verify_openrouter_generation({"data": data}, **options)
    assert result.provider_cost_usd == "0.00250"
    assert result.total_tokens == 11_000
    assert result.reasoning_tokens == 1_000


def test_paid_receipt_still_enforces_original_attempt_limit(paid_receipt):
    data, options = paid_receipt
    options["paid_route"].update(max_prompt_tokens=2_500, reserved_cost_usd="0.00115000")
    data["native_tokens_prompt"] = 2_500
    result = recovery.verify_openrouter_generation({"data": data}, **options)
    assert result.prompt_tokens == 2_500
    data["native_tokens_prompt"] += 1
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options)


@pytest.mark.parametrize("value", [Decimal("0"), Decimal("0.002501"), Decimal("0.01000000000001")])
def test_paid_receipt_preserves_authenticated_spend_conflict(paid_receipt, value):
    data, options = paid_receipt
    data["total_cost"] = value
    del data["native_tokens_completion"]
    with pytest.raises(recovery.OpenRouterCostConflict) as error:
        recovery.verify_openrouter_generation({"data": data}, **options)
    assert Decimal(error.value.evidence.provider_cost_usd) == value
    assert not recovery.is_verified_openrouter_generation(error.value.evidence)


@pytest.mark.parametrize(("field", "value"), [
    ("total_cost", None), ("total_cost", "0.00000460"), ("total_cost", Decimal("-0.000001")),
    ("data_region", "global"), ("endpoint_tag", "amazon-bedrock/us-east-1"), ("provider_name", "Different Provider"),
    ("model", "openai/gpt-oss-20b"), ("external_user", "different-attempt"), ("request_id", "req-different-1"),
    ("is_byok", True), ("native_tokens_prompt", 10_001), ("native_tokens_completion", 1001),
    ("native_tokens_reasoning", None), ("native_tokens_reasoning", 5),
    ("native_tokens_cached", 1), ("num_media_prompt", 1), ("cancelled", True),
])
def test_paid_receipt_rejects_mismatches_and_missing_or_invalid_metrics(paid_receipt, field, value):
    data, options = paid_receipt
    data[field] = value
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options)


@pytest.mark.parametrize(("field", "value"), [
    ("reserved_cost_usd", "0"), ("reserved_cost_usd", "0.01"), ("max_prompt_tokens", 10_001),
    ("max_completion_tokens", 1001), ("gateway", "https://openrouter.ai/api/v1"),
])
def test_paid_receipt_rejects_inconsistent_dispatch_binding(paid_receipt, field, value):
    data, options = paid_receipt
    options["paid_route"][field] = value
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options)


@pytest.mark.asyncio
async def test_paid_recovery_rejects_other_gateways_without_network(monkeypatch):
    _Client.calls = []
    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    for gateway in ("https://openrouter.ai/api/v1", "https://eu.openrouter.ai.example.test/api/v1"):
        with pytest.raises(recovery.ProviderReconciliationUnavailable):
            await recovery.fetch_openrouter_generation(
                "synthetic-test-key-not-a-secret", "gen-test-paid-001", gateway=gateway,
            )
    assert _Client.calls == []


@pytest.fixture
def experimental_receipt(paid_receipt):
    from src.core.openrouter_paid_test import BEDROCK_ENDPOINT_ID

    data, options = paid_receipt
    route = options["paid_route"]
    route.update(experimental=True, endpoint_id=BEDROCK_ENDPOINT_ID)
    del data["endpoint_tag"]
    item = {"endpoint_id": BEDROCK_ENDPOINT_ID, "provider_name": "Amazon Bedrock", "status": 200,
            "model_permaslug": route["model"], "is_byok": False, "id": "upstream"}
    data.update(workspace_id=route["workspace_id"], service_tier="default", provider_responses=[item],
                streamed=False, cancelled=False, upstream_id="upstream", native_tokens_cached=0,
                native_tokens_completion_images=0, num_fetches=0, num_input_audio_prompt=0,
                num_media_completion=0, num_media_prompt=0, num_search_results=0)
    return data, options


@pytest.mark.parametrize("case", [
    "valid", "chat", "no_tier", "wrong_chat", "wrong_get", "two_attempts", "no_attempts",
    "wrong_uuid", "bad_status", "byok", "foreign_model", "foreign_workspace", "legacy_pin",
    "item_error", "data_error", "envelope_error", "failed", "cached", "missing_count", "null_count",
    "wrong_tag", "upstream_conflict", "routed_priority", "tampered_pin",
])
def test_experimental_receipt_contract(experimental_receipt, case):
    from src.core.openrouter_paid_test import BEDROCK_ENDPOINT_ID

    data, options = experimental_receipt
    route = options["paid_route"]
    item = data["provider_responses"][0]
    envelope = {"data": data}
    item.update({
        "wrong_uuid": {"endpoint_id": str(uuid.uuid4())}, "bad_status": {"status": 400},
        "byok": {"is_byok": True}, "foreign_model": {"model_permaslug": "other"},
        "item_error": {"error": {}}, "upstream_conflict": {"id": "other"},
        "routed_priority": {"routed_service_tier": "priority"},
    }.get(case, {}))
    data.update({
        "wrong_get": {"service_tier": "priority"}, "two_attempts": {"provider_responses": [item, item]},
        "no_attempts": {"provider_responses": None}, "foreign_workspace": {"workspace_id": None},
        "failed": {"finish_reason": "error"}, "data_error": {"error": {}},
        "cached": {"native_tokens_cached": 1}, "null_count": {"num_fetches": None},
        "wrong_tag": {"endpoint_tag": "other"}, "chat": {"service_tier": None},
        "no_tier": {"service_tier": None},
    }.get(case, {}))
    if case == "envelope_error":
        envelope["error"] = {}
    if case == "missing_count":
        del data["num_fetches"]
    if case == "legacy_pin":
        del route["endpoint_id"]
    if case == "tampered_pin":
        route["endpoint_id"] = item["endpoint_id"] = str(uuid.uuid4())
    options["chat_tier"] = {"chat": "default", "wrong_get": "default", "wrong_chat": "priority"}.get(case)
    if case in ("valid", "chat"):
        result = recovery.verify_openrouter_generation(envelope, **options)
        assert result.endpoint_id == BEDROCK_ENDPOINT_ID and result.service_tier == "default"
        assert result.tier_source == ("chat" if case == "chat" else "generation")
    else:
        with pytest.raises(recovery.ProviderReconciliationUnavailable):
            recovery.verify_openrouter_generation(envelope, **options)


def test_lookup_diagnostics_never_copy_untrusted_keys_or_values():
    diagnostics = {}
    recovery._describe_lookup(b'{"data":{"private":"private","service_tier":null,'
                              b'"provider_responses":[{"endpoint_id":"private"}]}}', diagnostics)
    assert "private" not in repr(diagnostics)
    assert diagnostics["null"] == ["service_tier"]
    assert diagnostics["endpoint_matches"] is False
    assert diagnostics["upstream_success"] is False and diagnostics["byok_excluded"] is False
    recovery._describe_lookup(b'{"data":{},"data":{}}', diagnostics)
    assert diagnostics["malformed"] is True


_NULLABLE = (
    "native_tokens_completion_images", "num_fetches", "num_input_audio_prompt",
    "num_media_prompt", "num_search_results",
)


@pytest.mark.parametrize(("tier", "chat", "source"), [
    (None, None, "unreported"), (None, "default", "chat"), ("default", None, "generation"),
])
def test_text_cost_preserves_unknowns_without_double_billing_reasoning(experimental_receipt, tier, chat, source):
    data, options = experimental_receipt
    data.update(dict.fromkeys(_NULLABLE))
    data.update(service_tier=tier, cache_discount=None, web_search_engine=None, usage=data["total_cost"],
                upstream_inference_prompt_cost=Decimal("0.00000180"),
                upstream_inference_completions_cost=Decimal("0.00000280"))
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options, chat_tier=chat)
    result = recovery.verify_openrouter_generation({"data": data}, **options, chat_tier=chat, text_cost=True)
    assert result.receipt_policy == "text-cost-v1"
    assert result.unreported_counters == _NULLABLE
    assert result.service_tier == (tier or chat) and result.tier_source == source
    assert result.total_tokens == 14 and result.reasoning_tokens == 1
    assert result.provider_cost_usd == "0.00000460"


@pytest.mark.parametrize("field", [*_NULLABLE, "service_tier", "native_tokens_cached", "num_media_completion"])
def test_text_cost_never_synthesizes_missing_fields(experimental_receipt, field):
    data, options = experimental_receipt
    del data[field]
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options, text_cost=True)


@pytest.mark.parametrize(("name", "value"), [
    *((key, 1) for key in _NULLABLE), ("num_fetches", False), ("num_media_completion", None),
    ("native_tokens_cached", None), ("native_tokens_cached", 1), ("native_tokens_reasoning", None),
    ("service_tier", "priority"), ("cache_discount", Decimal("0.000001")), ("billed_duration_ms", 1),
    ("web_search_engine", "external"), ("preset_id", "synthetic"), ("upstream_inference_request_cost", 1),
    ("upstream_inference_prompt_cost", 0), ("upstream_inference_completions_cost", 0),
    ("usage", 0), ("usage", False), ("upstream_inference_cost", 1),
    ("total_cost", Decimal("0.000004600000000000000000001")),
    ("native_tokens_prompt", True), ("native_tokens_completion", "4"), ("native_tokens_prompt", 10 ** 30),
])
def test_text_cost_rejects_extras_and_conflicts(experimental_receipt, name, value):
    data, options = experimental_receipt
    data[name] = value
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options, text_cost=True)


def test_text_cost_requires_experimental_pin_and_original_prices(experimental_receipt):
    data, options = experimental_receipt
    route = options["paid_route"]
    assert recovery.text_cost_matches(route, Decimal("0.00250"), 10000, 1000)
    for changed in ({"prompt_price_usd": "0.00000019"}, {"completion_price_usd": "0.00000071"},
                    {"max_prompt_tokens": 9}, {"experimental": False}, {"endpoint_id": "foreign"}):
        assert not recovery.text_cost_matches({**route, **changed}, data["total_cost"], 10, 4)
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options, text_cost=True, chat_tier="priority")
    del route["endpoint_id"]
    data["endpoint_tag"] = route["upstream"]
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options, text_cost=True)
    free, free_options = _bound_receipt()
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(free, **free_options, text_cost=True)


@pytest.mark.asyncio
async def test_single_lookup_does_not_retry_even_on_404(monkeypatch):
    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(_Client, "calls", [])
    monkeypatch.setattr(_Client, "response_sequence", [_StreamingResponse(b"ignored", status=404)])
    monkeypatch.setattr(recovery.asyncio, "sleep", lambda _: pytest.fail("No retry delay permitted"))
    diagnostics = {}
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        await recovery.fetch_openrouter_generation(
            "synthetic-test-key-not-a-secret", "gen-test-paid-001", gateway="https://eu.openrouter.ai/api/v1",
            diagnostics=diagnostics, single_get=True,
        )
    assert len(_Client.calls) == 1
    assert diagnostics == {"statuses": [404], "stage": "lookup", "reason": "http_not_found",
                           "failures": ["http_not_found"]}


def _verify_rejected(payload, options, reason, **kwargs):
    diagnostics = {}
    with pytest.raises(recovery.ProviderReconciliationUnavailable) as failure:
        recovery.verify_openrouter_generation(payload, **options, diagnostics=diagnostics, **kwargs)
    assert diagnostics["stage"] == "verify" and diagnostics["reason"] == reason
    assert diagnostics["failures"][0] == reason
    assert "private-marker" not in repr(diagnostics) + str(failure.value)
    return diagnostics


@pytest.mark.parametrize(("wire", "reason"), [
    (b"", "body_empty"), pytest.param(b"x" * (recovery._MAX_BODY + 1), "body_oversized", id="oversized"),
    (b'{"private-marker":', "json_malformed"), (b'{"x":NaN}', "json_nonfinite"),
    (b'{"private-marker":1,"private-marker":0}', "json_duplicate_key"),
    (b'{"data":"\xff"}', "json_encoding"), pytest.param(b"[[[", "json_malformed", id="incomplete-array"),
    (b'{"data":1e999999999999999999999}', "json_number_invalid"),
    (b"[]", "envelope_invalid"), (b'{"data":null}', "data_invalid"),
])
def test_verify_parse_rejections_are_static(paid_receipt, wire, reason):
    _, options = paid_receipt
    assert _verify_rejected(wire, options, reason)["failures"] == [reason]


def test_parser_recursion_error_has_its_own_diagnostic(paid_receipt, monkeypatch):
    _, options = paid_receipt

    def depth_exceeded(*args, **kwargs):
        raise RecursionError("private-marker")

    monkeypatch.setattr(recovery.json, "loads", depth_exceeded)
    _verify_rejected(b"{}", options, "json_depth")


def test_deep_truncated_input_always_fails_closed(paid_receipt):
    # Depending on interpreter limits the decoder reaches EOF or its depth limit first.
    _, options = paid_receipt
    trace = {}
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(b"[" * 5000, **options, diagnostics=trace)
    assert trace["stage"] == "verify" and trace["reason"] in {"json_depth", "json_malformed"}
    assert trace["failures"] == [trace["reason"]]


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("total_cost", "private-marker", "total_cost_invalid"),
    ("external_user", "private-marker", "external_user_mismatch"),
    ("request_id", "private-marker", "request_id_mismatch"),
    ("created_at", "private-marker", "created_at_invalid"),
    ("created_at", "2026-12-05", "created_at_timezone"),
    ("created_at", "2022-01-01T10:00:00+00:00", "created_at_mismatch"),
    ("id", "private-marker", "generation_id_mismatch"),
    ("model", "private-marker", "generation_model_mismatch"),
    ("provider_name", "private-marker", "generation_provider_mismatch"),
    ("is_byok", True, "generation_byok"), ("endpoint_tag", "private-marker", "endpoint_tag_mismatch"),
    ("data_region", "private-marker", "paid_data_region"),
    ("cancelled", True, "cancelled_not_false"), ("streamed", None, "streamed_not_false"),
    ("response_cache_source_id", "private-marker", "response_cache_present"),
    ("workspace_id", "private-marker", "workspace_mismatch"),
    ("service_tier", "private-marker", "generation_tier_conflict"),
    ("native_tokens_total", 15, "native_tokens_total_mismatch"),
    ("native_tokens_prompt", False, "native_tokens_prompt_invalid"),
    ("native_tokens_completion", None, "native_tokens_completion_invalid"),
    ("native_tokens_reasoning", True, "reasoning_invalid"), ("native_tokens_reasoning", 5, "reasoning_range"),
    ("native_tokens_cached", False, "native_tokens_cached_invalid"),
    ("native_tokens_cached", 1, "native_tokens_cached_nonzero"),
    ("latency", None, "latency_invalid"), ("num_fetches", 2, "num_fetches_nonzero"),
    ("cache_discount", 1, "cache_discount_nonzero"),
    ("billed_duration_ms", 1, "billed_duration_ms_nonzero"),
    ("preset_id", "private-marker", "preset_present"),
    ("web_search_engine", "private-marker", "web_search_engine_present"),
    ("upstream_inference_cost", 1, "upstream_inference_cost_nonzero"),
    ("upstream_inference_cost", "private-marker", "upstream_inference_cost_invalid"),
    ("upstream_inference_request_cost", 1, "upstream_inference_request_cost_nonzero"),
    ("upstream_inference_prompt_cost", 0, "upstream_inference_prompt_cost_mismatch"),
    ("upstream_inference_completions_cost", 0, "upstream_inference_completions_cost_mismatch"),
    ("usage", 0, "usage_mismatch"), ("usage", False, "usage_invalid"),
    ("provider_responses", None, "provider_responses_invalid"),
    ("provider_responses", [], "provider_responses_count"),
    ("provider_responses", [False], "provider_attempt_invalid"),
])
def test_rejection_identifies_individual_field(experimental_receipt, field, value, reason):
    data, options = experimental_receipt
    data[field] = value
    _verify_rejected({"data": data}, options, reason, text_cost=True)


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("error", "private-marker", "provider_attempt_error"),
    ("status", 400, "provider_attempt_status"), ("endpoint_id", "private-marker", "provider_attempt_endpoint"),
    ("provider_name", "private-marker", "provider_attempt_name"), ("is_byok", True, "provider_attempt_byok"),
    ("model_permaslug", "private-marker", "provider_attempt_model"),
    ("routed_service_tier", "private-marker", "provider_attempt_routed_tier"),
    ("id", "private-marker", "provider_attempt_upstream_id"),
])
def test_rejection_identifies_attempt_field(experimental_receipt, field, value, reason):
    data, options = experimental_receipt
    data["provider_responses"][0][field] = value
    _verify_rejected({"data": data}, options, reason, text_cost=True)


def test_one_pass_diagnostics_exact_amount_and_independent_failures(experimental_receipt):
    data, options = experimental_receipt
    data.update(total_cost=Decimal("0.0000046000000000000000000000000001"),
                upstream_inference_cost=Decimal("0.000000000000001"), native_tokens_cached=1,
                service_tier=None, workspace_id="private-marker", latency=None)
    data["private-marker"] = "private-marker"
    data["provider_responses"][0].update(is_byok=True, endpoint_id="private-marker")
    del data["num_fetches"]
    result = _verify_rejected({"data": data}, options, "text_tariff_mismatch", text_cost=True,
                              observed_cost="0.0000046")
    assert result["chat_cost_matches"] is False
    assert result["generation_matches"] and result["attempt_matches"]
    assert not result["workspace_matches"] and not result["tariff_matches"]
    assert result["fields"]["service_tier"] == "null"
    assert result["failures"] == [
        "text_tariff_mismatch", "upstream_inference_cost_nonzero", "workspace_mismatch",
        "provider_attempt_endpoint", "provider_attempt_byok", "native_tokens_cached_nonzero",
        "num_fetches_missing", "latency_invalid",
    ]


def test_diagnostics_are_not_authority_and_do_not_leak_cost_or_ids(experimental_receipt):
    data, options = experimental_receipt
    trace = {"reason": "stale", "stage": "stale", "failures": ["stale"]}
    data["private-marker"] = "private-marker"
    evidence = recovery.verify_openrouter_generation({"data": data}, **options, text_cost=True,
                                                    observed_cost="0.00000001", diagnostics=trace)
    assert recovery.is_verified_openrouter_generation(evidence)
    assert trace["chat_cost_matches"] is False
    assert not {"reason", "stage", "failures"}.intersection(trace)
    for marker in ("private-marker", data["external_user"], data["id"], "0.00000001", "0.00000460"):
        assert marker not in repr(trace)


def test_verifier_unexpected_failure_does_not_expose_exception(experimental_receipt, monkeypatch):
    data, options = experimental_receipt

    def unexpected(*_args):
        raise RuntimeError("private-marker")

    monkeypatch.setattr(recovery, "verified_paid_route", unexpected)
    diagnostics = _verify_rejected({"data": data}, options, "verify_unexpected", text_cost=True)
    assert diagnostics["location"][0] == "src.core.provider_recovery"


@pytest.mark.asyncio
@pytest.mark.parametrize(("response", "reason"), [
    (_StreamingResponse(b"private-marker", status=401), "http_unauthorized"),
    (_StreamingResponse(b"private-marker", status=429), "http_rate_limited"),
    (_StreamingResponse(b"", headers={"content-encoding": "private-marker"}), "content_encoding_rejected"),
    (_StreamingResponse(b"", headers={"content-length": "private-marker"}), "content_length_invalid"),
    (_StreamingResponse(b"", headers={"content-length": "999999"}), "content_length_oversized"),
    (_StreamingResponse(b"x" * (recovery._MAX_BODY + 1)), "response_oversized"),
])
async def test_lookup_rejection_no_private_values(monkeypatch, response, reason):
    monkeypatch.setattr(recovery.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(_Client, "response_sequence", [response])
    trace = {}
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        await recovery.fetch_openrouter_generation("synthetic-private-marker", "gen-test-paid-001", diagnostics=trace)
    assert trace["stage"] == "lookup" and trace["reason"] == reason
    assert "private-marker" not in repr(trace)


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "reason"), [
    (recovery.httpx.ConnectError, "connection_failed"), (recovery.httpx.ReadError, "response_read_failed"),
    (recovery.httpx.ReadTimeout, "read_timeout"), (recovery.httpx.ConnectTimeout, "connect_timeout"),
    (recovery.httpx.ProtocolError, "protocol_error"), (TimeoutError, "lookup_deadline"),
    (RuntimeError, "lookup_unexpected"),
])
async def test_transport_failure_label_is_static(monkeypatch, error, reason):
    def fail(*_args, **_kwargs):
        raise error("private-marker")

    monkeypatch.setattr(recovery.httpx, "AsyncClient", fail)
    trace = {}
    with pytest.raises(recovery.ProviderReconciliationUnavailable) as failure:
        await recovery.fetch_openrouter_generation("synthetic-private-marker", "gen-test-paid-001", diagnostics=trace)
    assert trace["stage"] == "lookup" and trace["reason"] == reason
    assert "private-marker" not in repr(trace) + str(failure.value)


def test_cost_conflict_needs_matching_identity_and_lists_independent_failures(experimental_receipt):
    data, options = experimental_receipt
    data.update(total_cost=Decimal("0.02"), native_tokens_cached=1, latency=None)
    trace = {}
    with pytest.raises(recovery.OpenRouterCostConflict):
        recovery.verify_openrouter_generation({"data": data}, **options, text_cost=True, diagnostics=trace)
    assert trace["reason"] == "paid_cost_over_reserve"
    assert {"text_tariff_mismatch", "native_tokens_cached_nonzero", "latency_invalid"} <= set(trace["failures"])
    data["external_user"] = "foreign"
    with pytest.raises(recovery.ProviderReconciliationUnavailable) as failure:
        recovery.verify_openrouter_generation({"data": data}, **options, text_cost=True, diagnostics=trace)
    assert not isinstance(failure.value, recovery.OpenRouterCostConflict)
    assert trace["reason"] == "external_user_mismatch" and "paid_cost_over_reserve" in trace["failures"]


def test_usage_validator_internal_failure_is_not_an_invalid_receipt(experimental_receipt, monkeypatch):
    data, options = experimental_receipt

    def fail(*_args):
        raise RuntimeError("private-marker")

    monkeypatch.setattr(recovery, "RawProviderUsage", fail)
    _verify_rejected({"data": data}, options, "verify_unexpected", text_cost=True)


@pytest.mark.asyncio
async def test_commit_failure_after_refusal_keeps_both_diagnostics():
    from types import SimpleNamespace

    from src.core.db.repositories.billing_repo import _RecoveryDiagnostics

    trace = {}
    diagnostic = _RecoveryDiagnostics(SimpleNamespace(lookup_diagnostics=trace), "finalize")
    with pytest.raises(RuntimeError):
        async with diagnostic.watch():
            async with diagnostic.body():
                diagnostic.reject("cost_observation_mismatch")
            raise RuntimeError("private-marker")
    assert trace == {"stage": "finalize", "reason": "cost_observation_mismatch",
                     "failure_step": "commit_exception", "transaction": "commit_unknown"}


@pytest.mark.parametrize("omit_latency", [True, False])
def test_reviewed_receipt_preserves_unknown_latency_and_component_notes(experimental_receipt, omit_latency):
    data, options = experimental_receipt
    data.update(upstream_inference_cost=Decimal("0.000002"), upstream_inference_prompt_cost=0,
                upstream_inference_completions_cost=Decimal("0.00000279"), latency=None)
    if omit_latency:
        del data["latency"]
    trace = {}
    evidence = recovery.verify_openrouter_generation(
        {"data": data}, **options, text_cost=True, reviewed_test=True,
        observed_cost="0.0000046", diagnostics=trace,
    )
    assert evidence.receipt_policy == "text-cost-v2" and evidence.latency_ms is None
    assert evidence.receipt_notes == tuple(n for n in recovery.RECEIPT_NOTES if not n.startswith("streamed_"))
    assert evidence.provider_cost_usd == "0.00000460" and trace["chat_cost_matches"] and trace["tariff_matches"]
    assert trace["fields"]["latency"] == ("missing" if omit_latency else "null")
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options, text_cost=True)


@pytest.mark.parametrize(("field", "value"), [
    ("is_byok", True), ("is_byok", None), ("item_byok", True), ("item_byok", None),
    ("upstream_inference_request_cost", Decimal("0.00000001")), ("billed_duration_ms", 1),
    ("native_tokens_cached", 1), ("cache_discount", 1), ("num_fetches", 1),
    ("usage", 0), ("total_cost", Decimal("0.00000461")), ("total_cost", Decimal("0.02")),
    ("upstream_inference_cost", -1), ("upstream_inference_prompt_cost", "private-marker"),
    ("upstream_inference_completions_cost", True), ("latency", -1), ("latency", "private-marker"),
    ("workspace_id", "foreign"), ("data_region", "global"), ("external_user", "foreign"),
])
def test_reviewed_notes_never_override_a_blocker(experimental_receipt, field, value):
    data, options = experimental_receipt
    data.update(upstream_inference_cost=Decimal("0.000001"), latency=None)
    if field == "item_byok":
        data["provider_responses"][0]["is_byok"] = value
    else:
        data[field] = value
    trace = {}
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation(
            {"data": data}, **options, text_cost=True, reviewed_test=True,
            observed_cost="0.0000046", diagnostics=trace,
        )
    assert trace["reason"] and "private-marker" not in repr(trace)


def test_reviewed_policy_rejects_non_text_path(experimental_receipt):
    data, options = experimental_receipt
    with pytest.raises(recovery.ProviderReconciliationUnavailable):
        recovery.verify_openrouter_generation({"data": data}, **options, reviewed_test=True)


@pytest.mark.parametrize("state", ["missing", "null", "true", "false"])
def test_streamed_is_transport_only_on_reviewed_text_receipt(experimental_receipt, state):
    data, options = experimental_receipt
    data.update(dict.fromkeys(_NULLABLE))
    data.update(service_tier=None, upstream_inference_cost=0)
    if state == "missing":
        del data["streamed"]
    else:
        data["streamed"] = {"true": True, "false": False, "null": None}[state]
    trace = {}
    evidence = recovery.verify_openrouter_generation(
        {"data": data}, **options, text_cost=True, reviewed_test=True,
        observed_cost="0.00000460", diagnostics=trace,
    )
    assert trace["streamed_state"] == state and trace["chat_cost_matches"] and trace["tariff_matches"]
    assert evidence.receipt_notes == (() if state == "false" else ("streamed_" + state,))
    if state != "false":
        _verify_rejected({"data": data}, options, "streamed_not_false", text_cost=True)
    for conflict in ({"cancelled": True}, {"finish_reason": "error"}, {"is_byok": True},
                     {"external_user": "foreign"}, {"total_cost": Decimal("0.000005")}):
        with pytest.raises(recovery.ProviderReconciliationUnavailable):
            recovery.verify_openrouter_generation(
                {"data": {**data, **conflict}}, **options, text_cost=True, reviewed_test=True,
            )


@pytest.mark.parametrize("invalid", [0, 1, "private-marker", {}, []])
def test_streamed_malformed_rejected_without_data_echo(experimental_receipt, invalid):
    data, options = experimental_receipt
    data["streamed"] = invalid
    trace = _verify_rejected({"data": data}, options, "streamed_invalid", text_cost=True, reviewed_test=True)
    assert trace["streamed_state"] == "invalid"


@pytest.mark.parametrize("change", [
    {}, {"tokens_completion": 1001}, {"finish_reason": "stop"},
    {"native_finish_reason": "end_turn"}, {"native_tokens_completion": 999},
    {"native_tokens_cached": True}, {"num_search_results": 1},
    {"upstream_inference_prompt_cost": None}, {"usage": 0},
    {"upstream_inference_completions_cost": 0}, {"cancelled": True},
])
@pytest.mark.parametrize("model", ["openai/gpt-oss-20b", "openai/gpt-oss-120b"])
def test_truncated_reasoning_requires_independent_cost_breakdown(change, model):
    from decimal import Decimal
    from src.core.provider_recovery import _bedrock_itemized_cost_matches

    route = dict(model="openai/gpt-oss-20b", provider_name="Amazon Bedrock",
                 upstream="amazon-bedrock/eu-west-1", max_completion_tokens=1000,
                 prompt_price_usd="0.00000008", completion_price_usd="0.00000035",
                 request_price_usd="0")
    data = dict(native_tokens_prompt=3190, native_tokens_completion=1000,
                native_tokens_reasoning=1057, tokens_completion=1131,
                finish_reason="length", native_finish_reason="max_tokens",
                cancelled=False, native_tokens_cached=0, usage=Decimal("0.0006052"),
                upstream_inference_prompt_cost=Decimal("0.0002552"),
                upstream_inference_completions_cost=Decimal("0.00035"))
    if model == "openai/gpt-oss-120b":
        route.update(model=model, prompt_price_usd="0.00000018", completion_price_usd="0.00000070")
        data.update(native_tokens_prompt=3263, native_tokens_reasoning=1019, tokens_completion=1019,
                    usage=Decimal("0.00128734"), upstream_inference_prompt_cost=Decimal("0.00058734"),
                    upstream_inference_completions_cost=Decimal("0.0007"))
    cost = data["usage"]
    assert _bedrock_itemized_cost_matches(data | change, route, cost) is (not change)
    assert not _bedrock_itemized_cost_matches(data, route | {"model": "other/model"}, cost)
    assert not _bedrock_itemized_cost_matches(data, route, cost + Decimal("0.00001"))


@pytest.mark.parametrize("change", [
    {}, {"native_finish_reason": "max_tokens"}, {"finish_reason": "length"},
    {"native_tokens_reasoning": 834}, {"native_tokens_completion": True},
    {"cancelled": True}, {"native_tokens_cached": 1}, {"usage": 0},
    {"upstream_inference_prompt_cost": None}, {"upstream_inference_completions_cost": 0},
])
def test_completed_bedrock_reasoning_anomaly_is_cost_only(change):
    from decimal import Decimal
    from src.core.provider_recovery import _bedrock_itemized_cost_matches

    route = dict(model="openai/gpt-oss-120b", provider_name="Amazon Bedrock",
                 upstream="amazon-bedrock/eu-west-1", max_completion_tokens=1000,
                 prompt_price_usd="0.00000018", completion_price_usd="0.00000070",
                 request_price_usd="0")
    cost = Decimal("0.0011061")
    data = dict(native_tokens_prompt=3240, native_tokens_completion=747,
                native_tokens_reasoning=783, tokens_completion=833,
                finish_reason="stop", native_finish_reason="end_turn",
                cancelled=False, native_tokens_cached=0, usage=cost,
                upstream_inference_prompt_cost=Decimal("0.0005832"),
                upstream_inference_completions_cost=Decimal("0.0005229"))
    assert _bedrock_itemized_cost_matches(data | change, route, cost) is (not change)
    assert not _bedrock_itemized_cost_matches(data, route | {"max_completion_tokens": 746}, cost)
    assert not _bedrock_itemized_cost_matches(data, route | {"upstream": "other"}, cost)
