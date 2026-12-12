"""Authenticated, read-only provider reconciliation for A03 V1.

The request path never accepts user-supplied metrics. OpenRouter evidence is
looked up server-side using the configured key and a generation ID captured
from the provider response header. The response body is bounded and redacted
from errors/logs.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext

import httpx

from src.core.openrouter_recovery_models import recovery_model_matches
from src.core.provider_accounting import RawProviderUsage
from src.core.provider_evidence import (
    openrouter_cost_contract_required,
    paid_openrouter_usage_within_budget,
    parse_provider_usd,
    parse_stored_provider_usd,
    reject_provider_json_constant,
    safe_provider_generation_id,
    safe_provider_request_id,
    unique_provider_json_object,
    verified_free_route,
    verified_paid_route,
)

_ISSUER = object()
_MAX_BODY = 32 * 1024
_GENERATION_ENDPOINT = "https://openrouter.ai/api/v1/generation"
_PAID_TEST_GATEWAY = "https://eu.openrouter.ai/api/v1"
_GENERATION_LOOKUP_RETRY_DELAYS = (0.5, 1.0, 2.0)
_GENERATION_LOOKUP_TIMEOUT_SECONDS = 12.0
TEXT_NULLABLE_COUNTERS = (
    "native_tokens_completion_images", "num_fetches", "num_input_audio_prompt",
    "num_media_prompt", "num_search_results",
)


class ProviderReconciliationUnavailable(Exception):
    """Evidence could not safely resolve a dispatched attempt."""


@dataclass(frozen=True, slots=True, repr=False)
class OpenRouterGenerationIdentity:
    attempt_id: uuid.UUID
    generation_id: str
    request_id: str | None
    actual_model: str
    provider_cost_usd: str
    created_at: datetime
    provider_name: str | None
    route_binding: tuple[tuple[str, str | bool | int], ...] | None = field(repr=False)
    _issuer: object = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedOpenRouterGeneration(OpenRouterGenerationIdentity):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: int
    finish_reason: str
    reasoning_tokens: int | None = None
    endpoint_id: str | None = None
    service_tier: str | None = None
    tier_source: str | None = None
    receipt_policy: str | None = None
    unreported_counters: tuple[str, ...] = ()

    def __repr__(self):
        return "VerifiedOpenRouterGeneration(<verified>)"


class OpenRouterCostConflict(ProviderReconciliationUnavailable):
    """A correlated, authenticated receipt has spend outside its contract."""

    def __init__(self, evidence: OpenRouterGenerationIdentity):
        super().__init__("Provider cost conflicts with the dispatch contract")
        self.evidence = evidence


def text_cost_matches(route: dict, cost: Decimal, prompt: int, completion: int) -> bool:
    """Reproduce the original text tariff, including reasoning once in completion."""
    from src.core.openrouter_paid_test import (
        BEDROCK_ENDPOINT_ID,
        COMPLETION_PRICE_USD,
        MAX_COMPLETION_TOKENS,
        MAX_PROMPT_TOKENS,
        PROMPT_PRICE_USD,
    )

    if (type(route) is not dict or route.get("experimental") is not True
            or route.get("endpoint_id") != BEDROCK_ENDPOINT_ID
            or type(prompt) is not int or not 0 < prompt <= MAX_PROMPT_TOKENS
            or type(completion) is not int or not 0 < completion <= MAX_COMPLETION_TOKENS
            or type(cost) is not Decimal or not cost.is_finite() or cost <= 0):
        return False
    try:
        if (type(route["max_prompt_tokens"]) is not int or type(route["max_completion_tokens"]) is not int
                or not paid_openrouter_usage_within_budget(route, cost, prompt, completion)
                or parse_stored_provider_usd(route["prompt_price_usd"]) != PROMPT_PRICE_USD
                or parse_stored_provider_usd(route["completion_price_usd"]) != COMPLETION_PRICE_USD):
            return False
    except (KeyError, ValueError):
        return False
    with localcontext() as ctx:
        ctx.prec = 28
        return cost == PROMPT_PRICE_USD * prompt + COMPLETION_PRICE_USD * completion


def _text_cost_evidence(data, route, cost, prompt, completion):
    if ("service_tier" not in data or not text_cost_matches(route, cost, prompt, completion)
            or data.get("web_search_engine") is not None or data.get("preset_id") is not None):
        raise ProviderReconciliationUnavailable
    # A null ancillary count remains unknown. Reject evidence of other billing dimensions.
    try:
        for field in ("cache_discount", "upstream_inference_cost", "upstream_inference_request_cost",
                      "billed_duration_ms"):
            if data.get(field) is not None and parse_provider_usd(data[field]) != 0:
                raise ProviderReconciliationUnavailable
        if "usage" in data and parse_provider_usd(data["usage"]) != cost:
            raise ProviderReconciliationUnavailable
        for field, count, price in (
            ("upstream_inference_prompt_cost", prompt, "prompt_price_usd"),
            ("upstream_inference_completions_cost", completion, "completion_price_usd"),
        ):
            if (data.get(field) is not None
                    and parse_provider_usd(data[field]) != count * parse_stored_provider_usd(route[price])):
                raise ProviderReconciliationUnavailable
    except ValueError:
        raise ProviderReconciliationUnavailable from None
    return tuple(name for name in TEXT_NULLABLE_COUNTERS if name in data and data[name] is None)


def _experimental_receipt(data, route, chat_tier, *, text_cost):
    # A provider attempt is not a request ID. Never derive geography from the edge.
    responses = data.get("provider_responses")
    if (type(responses) is not list or len(responses) != 1 or type(responses[0]) is not dict
            or data.get("workspace_id") != route["workspace_id"]
            or data.get("response_cache_source_id") is not None
            or data.get("finish_reason") not in ("stop", "length")
            or "error" in data or data.get("cancelled") is not False
            or data.get("streamed") is not False):
        raise ProviderReconciliationUnavailable
    item = responses[0]
    if ("error" in item or type(item.get("status")) is not int or item["status"] != 200
            or item.get("endpoint_id") != route["endpoint_id"]
            or item.get("provider_name") != route["provider_name"]
            or item.get("is_byok") is not False
            or item.get("model_permaslug", route["model"]) != route["model"]
            or item.get("routed_service_tier") not in (None, "default")
            or (item.get("id") is not None and data.get("upstream_id") is not None
                and item["id"] != data["upstream_id"])):
        raise ProviderReconciliationUnavailable
    tier = data.get("service_tier")
    if (tier not in (None, "default") or chat_tier not in (None, "default")
            or (tier is None and chat_tier is None and not text_cost)):
        raise ProviderReconciliationUnavailable
    return {"endpoint_id": item["endpoint_id"], "service_tier": tier or chat_tier,
            "tier_source": "generation" if tier else ("chat" if chat_tier else "unreported")}


def verify_openrouter_generation(
    payload: bytes | dict,
    *,
    generation_id: str,
    attempt_id: uuid.UUID,
    requested_model: str,
    attempt_created_at: datetime,
    expected_request_id: str | None,
    free_route: dict | None = None,
    paid_route: dict | None = None,
    chat_tier: str | None = None,
    text_cost: bool = False,
    diagnostics: dict | None = None,
) -> VerifiedOpenRouterGeneration:
    """Verify account-authenticated OpenRouter metadata against one attempt."""
    if (type(text_cost) is not bool or not safe_provider_generation_id(generation_id)
            or (text_cost and (type(paid_route) is not dict or "endpoint_id" not in paid_route))
            or type(attempt_id) is not uuid.UUID or not attempt_id.int
            or type(requested_model) is not str or not requested_model
            or not isinstance(attempt_created_at, datetime)
            or attempt_created_at.tzinfo is None
            or (expected_request_id is not None
                and not safe_provider_request_id(expected_request_id))):
        raise ProviderReconciliationUnavailable
    if type(payload) is bytes:
        if not payload or len(payload) > _MAX_BODY:
            raise ProviderReconciliationUnavailable
        try:
            payload = json.loads(payload, parse_float=Decimal,
                                 object_pairs_hook=unique_provider_json_object,
                                 parse_constant=reject_provider_json_constant)
        except (ValueError, TypeError, InvalidOperation, RecursionError):
            raise ProviderReconciliationUnavailable from None
    if type(payload) is not dict or type(payload.get("data")) is not dict:
        raise ProviderReconciliationUnavailable
    data = payload["data"]
    try:
        provider_cost_usd = parse_provider_usd(data.get("total_cost"))
    except ValueError:
        raise ProviderReconciliationUnavailable from None
    metadata = {"provider": "openrouter", "requested_model": requested_model}
    route = None
    if paid_route is not None:
        route = verified_paid_route({
            **metadata, "task_type": "simulator", "openrouter_paid_test_route": paid_route,
        })
        if (free_route is not None or route is None or data.get("model") != route["model"]
                or data.get("provider_name") != route["provider_name"]
                or data.get("is_byok") is not False or data.get("data_region") != "europe"
                or data.get("endpoint_tag", route["upstream"]) != route["upstream"]):
            raise ProviderReconciliationUnavailable
    elif free_route is not None:
        metadata["openrouter_free_route"] = free_route
        route = verified_free_route(metadata)
        if (route is None or data.get("model") != route["model"]
                or data.get("provider_name") != route["provider_name"]
                or data.get("is_byok") is not False
                or data.get("data_region", "global") != "global"):
            raise ProviderReconciliationUnavailable
    returned_id = data.get("id")
    if text_cost and diagnostics is not None:
        diagnostics.update(
            generation_matches=returned_id == generation_id,
            attempt_matches=data.get("external_user") == str(attempt_id),
            workspace_matches=data.get("workspace_id") == route["workspace_id"],
            tariff_matches=text_cost_matches(
                route, provider_cost_usd, data.get("native_tokens_prompt"), data.get("native_tokens_completion"),
            ),
        )
    if (returned_id != generation_id or data.get("external_user") != str(attempt_id)
            or type(data.get("model")) is not str
            or (route is None and not recovery_model_matches(
                requested_model, data.get("model"), provider_cost_usd,
            ))):
        raise ProviderReconciliationUnavailable
    request_id = data.get("request_id")
    if request_id is not None and not safe_provider_request_id(request_id):
        raise ProviderReconciliationUnavailable
    if expected_request_id is not None and request_id != expected_request_id:
        raise ProviderReconciliationUnavailable
    try:
        created_at = datetime.fromisoformat(data["created_at"].replace("Z", "+00:00"))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ProviderReconciliationUnavailable from None
    if created_at.tzinfo is None:
        raise ProviderReconciliationUnavailable
    created_at = created_at.astimezone(timezone.utc)
    expected_at = attempt_created_at.astimezone(timezone.utc)
    if abs((created_at - expected_at).total_seconds()) > 900:
        raise ProviderReconciliationUnavailable
    identity = {
        "attempt_id": attempt_id, "generation_id": generation_id, "request_id": request_id,
        "actual_model": data["model"], "provider_cost_usd": format(provider_cost_usd, "f"),
        "created_at": created_at, "provider_name": route["provider_name"] if route is not None else None,
        "route_binding": tuple(sorted(route.items())) if route is not None else None,
        "_issuer": _ISSUER,
    }
    if ((paid_route is not None
             and not 0 < provider_cost_usd <= parse_stored_provider_usd(route["reserved_cost_usd"]))
            or (openrouter_cost_contract_required(metadata) and provider_cost_usd != 0)):
        # A correlated charge is evidence of a conflict even when the receipt
        # cannot establish valid usage. Do not retain the unverified metrics.
        raise OpenRouterCostConflict(OpenRouterGenerationIdentity(**identity))
    finish_reason = data.get("finish_reason")
    if type(finish_reason) is not str or not finish_reason or len(finish_reason) > 64:
        raise ProviderReconciliationUnavailable

    # Native counts are authoritative for provider accounting. Normalized
    # tokens_prompt/completion are never used as a fallback.
    prompt_tokens, completion_tokens = (
        data.get("native_tokens_prompt"), data.get("native_tokens_completion"),
    )
    unreported = ()
    if text_cost:
        unreported = _text_cost_evidence(data, route, provider_cost_usd, prompt_tokens, completion_tokens)
    try:
        usage = RawProviderUsage(
            data["model"], prompt_tokens, completion_tokens,
            prompt_tokens + completion_tokens,
        )
    except Exception:
        raise ProviderReconciliationUnavailable from None

    if "native_tokens_total" in data and (
        type(data["native_tokens_total"]) is not int or data["native_tokens_total"] != usage.total_tokens
    ):
        raise ProviderReconciliationUnavailable
    reasoning = data.get("native_tokens_reasoning")
    if (reasoning is None and route is not None and route["reasoning_required"]
            or reasoning is not None and (
                type(reasoning) is not int or not 0 <= reasoning <= usage.completion_tokens
            )):
        raise ProviderReconciliationUnavailable

    receipt = {}
    if paid_route is not None and "endpoint_id" in route:
        if "error" in payload:
            raise ProviderReconciliationUnavailable
        receipt = _experimental_receipt(data, route, chat_tier, text_cost=text_cost)
        if text_cost:
            receipt.update(receipt_policy="text-cost-v1", unreported_counters=unreported)
    counter_default = None if receipt else 0
    if paid_route is not None and (
        (route.get("experimental") is True and "endpoint_id" not in route
         and (data.get("endpoint_tag") != route["upstream"] or data.get("service_tier") != "default"
              or data.get("workspace_id", route["workspace_id"]) != route["workspace_id"]
              or data.get("response_cache_source_id") is not None))
        or not paid_openrouter_usage_within_budget(route, provider_cost_usd, prompt_tokens, completion_tokens)
        or data.get("cancelled", False) is not False
        or any(type(data.get(name, counter_default)) is not int or data.get(name, 0) != 0 for name in (
            "native_tokens_cached", "num_media_completion", *TEXT_NULLABLE_COUNTERS,
        ) if name not in unreported)
    ):
        raise ProviderReconciliationUnavailable

    try:
        latency = parse_provider_usd(data.get("latency"))
    except ValueError:
        raise ProviderReconciliationUnavailable from None
    return VerifiedOpenRouterGeneration(
        **identity,
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        total_tokens=usage.total_tokens,
        latency_ms=int(round(latency)),
        finish_reason=finish_reason, reasoning_tokens=reasoning, **receipt,
    )


def is_verified_openrouter_generation(value) -> bool:
    return type(value) is VerifiedOpenRouterGeneration and value._issuer is _ISSUER


def is_verified_openrouter_identity(value) -> bool:
    return type(value) in {OpenRouterGenerationIdentity, VerifiedOpenRouterGeneration} and value._issuer is _ISSUER


def _describe_lookup(body, diagnostics):
    """Fixed labels only. Never copy provider-supplied values, names or error messages."""
    try:
        envelope = json.loads(body, object_pairs_hook=unique_provider_json_object,
                              parse_constant=reject_provider_json_constant, parse_float=Decimal)
        data = envelope["data"]
        if type(data) is not dict:
            return
        fields = (
            "external_user", "request_id", "workspace_id", "service_tier", "total_cost",
            "native_tokens_cached", "native_tokens_completion_images", "native_tokens_reasoning",
            "native_tokens_prompt", "native_tokens_completion", "num_fetches", "num_media_prompt",
            "num_input_audio_prompt", "num_media_completion", "num_search_results", "provider_responses",
        )
        diagnostics["missing"] = [key for key in fields if key not in data]
        diagnostics["null"] = [key for key in fields if key in data and data[key] is None]
        attempts = data.get("provider_responses")
        if type(attempts) is list:
            diagnostics["single_attempt"] = len(attempts) == 1
            if len(attempts) == 1 and type(attempts[0]) is dict:
                from src.core.openrouter_paid_test import BEDROCK_ENDPOINT_ID, MODEL

                item = attempts[0]
                diagnostics["endpoint_matches"] = item.get("endpoint_id") == BEDROCK_ENDPOINT_ID
                diagnostics["upstream_success"] = type(item.get("status")) is int and item["status"] == 200
                diagnostics["provider_matches"] = item.get("provider_name") == data.get("provider_name") == "Amazon Bedrock"
                diagnostics["model_matches"] = item.get("model_permaslug", MODEL) == data.get("model") == MODEL
                diagnostics["byok_excluded"] = item.get("is_byok") is False and data.get("is_byok") is False
                diagnostics["upstream_id_conflict"] = (
                    item.get("id") is not None and data.get("upstream_id") is not None
                    and item["id"] != data["upstream_id"]
                )
    except (ValueError, KeyError, TypeError, InvalidOperation, RecursionError):
        diagnostics["malformed"] = True


async def fetch_openrouter_generation(
    api_key: str, generation_id: str, *, gateway: str | None = None, diagnostics: dict | None = None,
    single_get: bool = False,
) -> bytes:
    """Read one OpenRouter generation, retrying only brief metadata-index 404s."""
    if (type(single_get) is not bool or type(api_key) is not str or len(api_key) < 16
            or not safe_provider_generation_id(generation_id)
            or gateway not in (None, _PAID_TEST_GATEWAY)):
        raise ProviderReconciliationUnavailable
    endpoint = _GENERATION_ENDPOINT if gateway is None else f"{_PAID_TEST_GATEWAY}/generation"
    try:
        # OpenRouter may index a completed generation a few seconds after the
        # completion response. A 404 is retried for a short fixed window only;
        # every other status and all transport errors remain immediate failures.
        async with (
            asyncio.timeout(_GENERATION_LOOKUP_TIMEOUT_SECONDS),
            httpx.AsyncClient(
                trust_env=False, follow_redirects=False, verify=True,
                timeout=httpx.Timeout(8.0, connect=3.0),
            ) as client,
        ):
            for attempt in range(len(_GENERATION_LOOKUP_RETRY_DELAYS) + 1):
                async with client.stream(
                    "GET", endpoint, params={"id": generation_id},
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Accept-Encoding": "identity",
                    },
                ) as response:
                    if diagnostics is not None:
                        diagnostics.setdefault("statuses", []).append(response.status_code)
                    if response.status_code != 404:
                        if response.status_code != 200:
                            raise ProviderReconciliationUnavailable
                        if (
                            response.headers.get("content-encoding", "identity").lower()
                            not in {"", "identity"}
                        ):
                            raise ProviderReconciliationUnavailable
                        length = response.headers.get("content-length")
                        if length is not None and (
                            not length.isdigit() or int(length) > _MAX_BODY
                        ):
                            raise ProviderReconciliationUnavailable
                        chunks = bytearray()
                        async for chunk in response.aiter_raw():
                            if len(chunks) + len(chunk) > _MAX_BODY:
                                raise ProviderReconciliationUnavailable
                            chunks.extend(chunk)
                        if diagnostics is not None:
                            _describe_lookup(chunks, diagnostics)
                        return bytes(chunks)

                if single_get or attempt >= len(_GENERATION_LOOKUP_RETRY_DELAYS):
                    raise ProviderReconciliationUnavailable
                await asyncio.sleep(_GENERATION_LOOKUP_RETRY_DELAYS[attempt])
            raise ProviderReconciliationUnavailable
    except ProviderReconciliationUnavailable:
        raise
    except Exception:
        raise ProviderReconciliationUnavailable from None


def configured_openrouter_key() -> str:
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if len(key) < 16:
        raise ProviderReconciliationUnavailable
    return key
