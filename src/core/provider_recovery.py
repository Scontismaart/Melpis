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
from src.core.provider_accounting import ProviderAccountingError, RawProviderUsage
from src.core.provider_evidence import (
    commercial_openrouter_usage_within_budget,
    openrouter_cost_contract_required,
    paid_openrouter_usage_within_budget,
    parse_provider_usd,
    parse_stored_provider_usd,
    reject_provider_json_constant,
    safe_provider_generation_id,
    safe_provider_request_id,
    unique_provider_json_object,
    verified_commercial_route,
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
    latency_ms: int | None
    finish_reason: str
    reasoning_tokens: int | None = None
    endpoint_id: str | None = None
    service_tier: str | None = None
    tier_source: str | None = None
    receipt_policy: str | None = None
    unreported_counters: tuple[str, ...] = ()
    receipt_notes: tuple[str, ...] = ()
    anomalous_reasoning_tokens: int | None = None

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


class _Checks:
    """Static rejection labels only. The diagnostic sink is never consulted for decisions."""

    def __init__(self, diagnostics, stage):
        self.conflict = None
        self.diagnostics = diagnostics
        self.stage = stage
        self.failures = []
        if diagnostics is not None:
            for name in ("reason", "stage", "failures"):
                diagnostics.pop(name, None)

    def check(self, condition, reason, *, flag=None):
        if flag and self.diagnostics is not None:
            self.diagnostics[flag] = bool(condition)
        if not condition:
            self.failures.append(reason)
        return bool(condition)

    def stop(self, reason):
        self.check(False, reason)
        self.finish()

    def finish(self):
        if not self.failures:
            return
        if self.diagnostics is not None:
            self.diagnostics.update(stage=self.stage, reason=self.failures[0], failures=list(self.failures))
        if self.conflict is not None:
            raise OpenRouterCostConflict(self.conflict) from None
        raise ProviderReconciliationUnavailable from None

    def unexpected(self, exc):
        if self.diagnostics is not None:
            from src.core.recovery_diagnostics import record_failure

            record_failure(self.diagnostics, self.stage, exc)
        self.stop("verify_unexpected" if self.stage == "verify" else "lookup_unexpected")

    def amount(self, data, name):
        # Callers pass only literal fields from the API schema, never keys from the payload.
        try:
            return parse_provider_usd(data.get(name))
        except ValueError:
            self.check(False, name + "_invalid")
            return None


RECEIPT_NOTES = (
    "upstream_inference_cost_nonzero", "upstream_inference_prompt_cost_mismatch",
    "upstream_inference_completions_cost_mismatch", "streamed_true", "streamed_null", "streamed_missing",
    "latency_unreported",
)


def _text_cost_evidence(data, route, cost, prompt, completion, checks, notes):
    checks.check("service_tier" in data, "service_tier_missing")
    tariff = text_cost_matches(route, cost, prompt, completion)
    checks.check(tariff, "text_tariff_mismatch", flag="tariff_matches")
    checks.check(data.get("web_search_engine") is None, "web_search_engine_present")
    checks.check(data.get("preset_id") is None, "preset_present")
    for name in ("cache_discount", "upstream_inference_cost", "upstream_inference_request_cost",
                 "billed_duration_ms"):
        if data.get(name) is not None:
            amount = checks.amount(data, name)
            if amount is not None:
                if name == "upstream_inference_cost" and notes is not None and amount > 0:
                    # The reviewed workspace has no Bedrock key. Both authenticated
                    # is_byok flags must still explicitly be false.
                    notes.append("upstream_inference_cost_nonzero")
                else:
                    checks.check(amount == 0, name + "_nonzero")
    if "usage" in data:
        amount = checks.amount(data, "usage")
        if amount is not None and cost is not None:
            checks.check(amount == cost, "usage_mismatch")
    for name, count, price, limit in (
        ("upstream_inference_prompt_cost", prompt, "prompt_price_usd", "max_prompt_tokens"),
        ("upstream_inference_completions_cost", completion, "completion_price_usd", "max_completion_tokens"),
    ):
        if data.get(name) is not None:
            amount = checks.amount(data, name)
            if amount is not None and type(count) is int and 0 < count <= route[limit]:
                with localcontext() as ctx:
                    ctx.prec = 28
                    if amount != count * parse_stored_provider_usd(route[price]):
                        if notes is not None:
                            notes.append(name + "_mismatch")
                        else:
                            checks.check(False, name + "_mismatch")
    return tuple(name for name in TEXT_NULLABLE_COUNTERS if name in data and data[name] is None)


def _experimental_receipt(data, route, chat_tier, *, text_cost, checks, notes):
    # A provider attempt is not a request ID. Never derive geography from the edge.
    responses = data.get("provider_responses")
    endpoint_id = None
    checks.check(data.get("workspace_id") == route["workspace_id"], "workspace_mismatch", flag="workspace_matches")
    checks.check(data.get("response_cache_source_id") is None, "response_cache_present")
    checks.check(data.get("finish_reason") in ("stop", "length"), "finish_reason_unsuccessful")
    checks.check("error" not in data, "generation_error")
    # The reviewed Test has an independently fenced, complete JSON Chat result.
    # Generation.streamed describes transport, not spend, cancellation or delivery.
    streamed = data.get("streamed")
    state = ("missing" if "streamed" not in data else "null" if streamed is None
             else "true" if streamed is True else "false" if streamed is False else "invalid")
    if checks.diagnostics is not None:
        checks.diagnostics["streamed_state"] = state
    if notes is None:
        checks.check(streamed is False, "streamed_not_false")
    elif checks.check(state != "invalid", "streamed_invalid") and state != "false":
        notes.append("streamed_" + state)
    if (checks.check(type(responses) is list, "provider_responses_invalid")
            and checks.check(len(responses) == 1, "provider_responses_count")
            and checks.check(type(responses[0]) is dict, "provider_attempt_invalid")):
        item = responses[0]
        checks.check("error" not in item, "provider_attempt_error")
        checks.check(type(item.get("status")) is int and item["status"] == 200, "provider_attempt_status")
        endpoint_id = item.get("endpoint_id")
        checks.check(endpoint_id == route["endpoint_id"], "provider_attempt_endpoint")
        checks.check(item.get("provider_name") == route["provider_name"], "provider_attempt_name")
        checks.check(item.get("is_byok") is False, "provider_attempt_byok")
        checks.check(item.get("model_permaslug", route["model"]) == route["model"], "provider_attempt_model")
        checks.check(item.get("routed_service_tier") in (None, "default"), "provider_attempt_routed_tier")
        if item.get("id") is not None and data.get("upstream_id") is not None:
            checks.check(item["id"] == data["upstream_id"], "provider_attempt_upstream_id")
    tier = data.get("service_tier")
    checks.check(tier in (None, "default"), "generation_tier_conflict")
    checks.check(chat_tier in (None, "default"), "chat_tier_conflict")
    checks.check(tier is not None or chat_tier is not None or text_cost, "tier_unreported")
    return {"endpoint_id": endpoint_id, "service_tier": tier or chat_tier,
            "tier_source": "generation" if tier else ("chat" if chat_tier else "unreported")}


def _decode_receipt(payload, checks):
    def unique_fields(pairs):
        try:
            return unique_provider_json_object(pairs)
        except ValueError:
            checks.stop("json_duplicate_key")

    def reject_constant(_value):
        checks.stop("json_nonfinite")

    if type(payload) is bytes:
        if not payload:
            checks.stop("body_empty")
        if len(payload) > _MAX_BODY:
            checks.stop("body_oversized")
        try:
            payload = json.loads(payload, parse_float=Decimal, object_pairs_hook=unique_fields,
                                 parse_constant=reject_constant)
        except UnicodeDecodeError:
            checks.stop("json_encoding")
        except RecursionError:
            checks.stop("json_depth")
        except json.JSONDecodeError:
            checks.stop("json_malformed")
        except (ValueError, InvalidOperation):
            checks.stop("json_number_invalid")
    if type(payload) is not dict:
        checks.stop("envelope_invalid")
    if type(payload.get("data")) is not dict:
        checks.stop("data_invalid")
    return payload


def _checked_timestamp(data, attempt_created_at, checks):
    try:
        created = datetime.fromisoformat(data["created_at"].replace("Z", "+00:00"))
        if created.tzinfo is None:
            checks.check(False, "created_at_timezone")
            return None
        created = created.astimezone(timezone.utc)
        age = (created - attempt_created_at.astimezone(timezone.utc)).total_seconds()
        checks.check(abs(age) <= 900, "created_at_mismatch")
        return created
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        checks.check(False, "created_at_invalid")
        return None


def _bedrock_itemized_cost_matches(data, route, cost):
    """Allow cost recovery only. Never infer a valid reasoning breakdown."""
    if not route or route["model"] not in ("openai/gpt-oss-20b", "openai/gpt-oss-120b") or (
        route["upstream"] != "amazon-bedrock/eu-west-1"
        or route["provider_name"] != "Amazon Bedrock"
        or data.get("cancelled") is not False
        or type(data.get("native_tokens_completion")) is not int
        or type(data.get("native_tokens_reasoning")) is not int
        or type(data.get("tokens_completion")) is not int
        or not 0 < data["native_tokens_completion"] < data["native_tokens_reasoning"] <= data["tokens_completion"] <= 131072
        or type(data.get("native_tokens_cached")) is not int or data["native_tokens_cached"] != 0
    ):
        return False
    finish = (data.get("finish_reason"), data.get("native_finish_reason"))
    completion = data["native_tokens_completion"]
    limit = route["max_completion_tokens"]
    if not (
        (finish == ("length", "max_tokens") and completion == limit)
        or (finish == ("stop", "end_turn") and completion < limit)
    ):
        return False
    for name in ("num_media_completion", *TEXT_NULLABLE_COUNTERS, "upstream_inference_request_cost"):
        value = data.get(name)
        if value is not None and (type(value) is not int or value != 0):
            return False
    try:
        prompt = parse_stored_provider_usd(route["prompt_price_usd"]) * data["native_tokens_prompt"]
        output = parse_stored_provider_usd(route["completion_price_usd"]) * data["native_tokens_completion"]
        return (parse_stored_provider_usd(route["request_price_usd"]) == 0
                and parse_provider_usd(data.get("upstream_inference_prompt_cost")) == prompt > 0
                and parse_provider_usd(data.get("upstream_inference_completions_cost")) == output > 0
                and parse_provider_usd(data.get("usage")) == cost == prompt + output)
    except ValueError:
        return False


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
    commercial_route: dict | None = None,
    chat_tier: str | None = None,
    text_cost: bool = False,
    diagnostics: dict | None = None,
    observed_cost: str | None = None,
    reviewed_test: bool = False,
) -> VerifiedOpenRouterGeneration:
    """Verify account-authenticated OpenRouter metadata against one attempt."""
    checks = _Checks(diagnostics, "verify")
    try:
        return _verify_generation(
            payload, generation_id, attempt_id, requested_model, attempt_created_at, expected_request_id,
            free_route, paid_route, commercial_route, chat_tier, text_cost, observed_cost, reviewed_test, checks,
        )
    except ProviderReconciliationUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - never expose a parser or provider exception.
        checks.unexpected(exc)


def _verify_generation(payload, generation_id, attempt_id, requested_model, attempt_created_at,
                       expected_request_id, free_route, paid_route, commercial_route, chat_tier, text_cost,
                       observed_cost, reviewed_test, checks):
    checks.check(type(reviewed_test) is bool and (not reviewed_test or text_cost is True), "invalid_reviewed_scope")
    notes = [] if reviewed_test else None
    checks.check(type(text_cost) is bool, "text_policy_invalid")
    checks.check(safe_provider_generation_id(generation_id), "expected_generation_id_invalid")
    checks.check(not text_cost or (type(paid_route) is dict and "endpoint_id" in paid_route), "text_route_required")
    checks.check(type(attempt_id) is uuid.UUID and attempt_id.int, "attempt_id_invalid")
    checks.check(type(requested_model) is str and requested_model, "requested_model_invalid")
    checks.check(isinstance(attempt_created_at, datetime) and attempt_created_at.tzinfo is not None,
                 "attempt_timestamp_invalid")
    checks.check(expected_request_id is None or safe_provider_request_id(expected_request_id),
                 "expected_request_id_invalid")
    checks.finish()
    payload = _decode_receipt(payload, checks)
    data = payload["data"]
    if text_cost and checks.diagnostics is not None:
        from src.core.recovery_diagnostics import record_field_states

        record_field_states(checks.diagnostics, data, observed_cost)
    metadata = {"provider": "openrouter", "requested_model": requested_model}
    route = None
    if paid_route is not None:
        if free_route is not None or commercial_route is not None:
            checks.stop("ambiguous_route")
        route = verified_paid_route({
            **metadata, "task_type": "simulator", "openrouter_paid_test_route": paid_route,
        })
        if route is None:
            checks.stop("paid_route_invalid")
        checks.check(data.get("data_region") == "europe", "paid_data_region")
        checks.check(data.get("endpoint_tag", route["upstream"]) == route["upstream"], "endpoint_tag_mismatch")
    elif commercial_route is not None:
        if free_route is not None:
            checks.stop("ambiguous_route")
        route = verified_commercial_route({
            **metadata, "openrouter_commercial_route": commercial_route,
        })
        if route is None:
            checks.stop("commercial_route_invalid")
        checks.check(data.get("data_region") == "europe", "commercial_data_region")
        checks.check(data.get("endpoint_tag", route["upstream"]) == route["upstream"], "endpoint_tag_mismatch")
    elif free_route is not None:
        metadata["openrouter_free_route"] = free_route
        route = verified_free_route(metadata)
        if route is None:
            checks.stop("free_route_invalid")
        checks.check(data.get("data_region", "global") == "global", "free_data_region")

    # Preserve the original conflict boundary: only a correlated charge can conflict.
    cost = checks.amount(data, "total_cost")
    allowed_models: set[str] = set()
    if route is not None:
        allowed_models = {route["model"]}
        if "canonical_slug" in route:
            allowed_models.add(route["canonical_slug"])
        checks.check(data.get("model") in allowed_models, "generation_model_mismatch")
        checks.check(data.get("provider_name") == route["provider_name"], "generation_provider_mismatch")
        checks.check(data.get("is_byok") is False, "generation_byok")
    elif cost is not None and type(data.get("model")) is str:
        checks.check(recovery_model_matches(requested_model, data["model"], cost), "unbound_model_mismatch")
    checks.check(type(data.get("model")) is str, "generation_model_invalid")
    checks.check(data.get("id") == generation_id, "generation_id_mismatch", flag="generation_matches")
    checks.check(data.get("external_user") == str(attempt_id), "external_user_mismatch", flag="attempt_matches")
    request_id = data.get("request_id")
    checks.check(request_id is None or safe_provider_request_id(request_id), "request_id_invalid")
    checks.check(expected_request_id is None or request_id == expected_request_id, "request_id_mismatch")
    created_at = _checked_timestamp(data, attempt_created_at, checks)
    identity = None
    if not checks.failures:
        identity = {
            "attempt_id": attempt_id, "generation_id": generation_id, "request_id": request_id,
            "actual_model": data["model"], "provider_cost_usd": format(cost, "f"), "created_at": created_at,
            "provider_name": route["provider_name"] if route is not None else None,
            "route_binding": tuple(sorted(route.items())) if route is not None else None, "_issuer": _ISSUER,
        }
    if cost is not None:
        if paid_route is not None or commercial_route is not None:
            checks.check(cost > 0, "paid_cost_zero")
            checks.check(cost <= parse_stored_provider_usd(route["reserved_cost_usd"]), "paid_cost_over_reserve")
        elif openrouter_cost_contract_required(metadata):
            checks.check(cost == 0, "free_cost_nonzero")
    # Only a fully correlated identity may bind a spend conflict. Other
    # diagnostic findings cannot confer that authority.
    if identity is not None and checks.failures:
        checks.conflict = OpenRouterGenerationIdentity(**identity)

    finish_reason = data.get("finish_reason")
    checks.check(type(finish_reason) is str and 0 < len(finish_reason) <= 64, "finish_reason_invalid")
    prompt = data.get("native_tokens_prompt")
    completion = data.get("native_tokens_completion")
    valid_prompt = checks.check(type(prompt) is int, "native_tokens_prompt_invalid")
    valid_completion = checks.check(type(completion) is int, "native_tokens_completion_invalid")
    if valid_prompt and valid_completion:
        try:
            usage = RawProviderUsage(data.get("model"), prompt, completion, prompt + completion)
        except ProviderAccountingError:
            checks.check(False, "native_usage_invalid")
        if "native_tokens_total" in data:
            checks.check(type(data["native_tokens_total"]) is int and data["native_tokens_total"] == prompt + completion,
                         "native_tokens_total_mismatch")
    anomaly = None
    reasoning = data.get("native_tokens_reasoning")
    if reasoning is None:
        checks.check(route is None or not route["reasoning_required"], "reasoning_unreported")
    elif checks.check(type(reasoning) is int, "reasoning_invalid"):
        if (commercial_route is not None and valid_prompt and valid_completion
                and reasoning > completion and _bedrock_itemized_cost_matches(data, route, cost)):
            anomaly, reasoning = reasoning, None
        else:
            checks.check(reasoning >= 0 and (not valid_completion or reasoning <= completion), "reasoning_range")

    receipt = {}
    if paid_route is not None:
        unreported = ()
        if text_cost:
            unreported = _text_cost_evidence(data, route, cost, prompt, completion, checks, notes)
        if "endpoint_id" in route:
            checks.check("error" not in payload, "envelope_error")
            receipt = _experimental_receipt(data, route, chat_tier, text_cost=text_cost, checks=checks, notes=notes)
            if text_cost:
                receipt.update(receipt_policy="text-cost-v2" if reviewed_test else "text-cost-v1",
                               unreported_counters=unreported)
        elif route.get("experimental") is True:
            checks.check("endpoint_tag" in data, "endpoint_tag_missing")
            checks.check(data.get("service_tier") == "default", "legacy_tier_mismatch")
            checks.check(data.get("workspace_id", route["workspace_id"]) == route["workspace_id"], "workspace_mismatch")
            checks.check(data.get("response_cache_source_id") is None, "response_cache_present")
        if (valid_prompt and valid_completion and cost is not None
                and not paid_openrouter_usage_within_budget(route, cost, prompt, completion)):
            checks.check(0 < prompt <= route["max_prompt_tokens"], "native_tokens_prompt_limit")
            checks.check(0 < completion <= route["max_completion_tokens"], "native_tokens_completion_limit")
            checks.check(False, "usage_outside_budget")
        checks.check(data.get("cancelled", None if receipt else False) is False, "cancelled_not_false")
        for name in ("native_tokens_cached", "num_media_completion", *TEXT_NULLABLE_COUNTERS):
            if name in unreported:
                continue
            if name not in data:
                checks.check(not receipt, name + "_missing")
            elif checks.check(type(data[name]) is int, name + "_invalid"):
                checks.check(data[name] == 0, name + "_nonzero")
    elif commercial_route is not None:
        checks.check("error" not in payload, "envelope_error")
        checks.check("error" not in data, "generation_error")
        checks.check(data.get("finish_reason") in ("stop", "length"), "finish_reason_unsuccessful")
        checks.check(data.get("cancelled", False) is False, "cancelled_not_false")
        checks.check(data.get("service_tier") in (None, "default"), "commercial_tier_conflict")
        checks.check(data.get("response_cache_source_id") is None, "response_cache_present")
        checks.check(data.get("web_search_engine") is None, "web_search_engine_present")
        checks.check(data.get("num_search_results") in (None, 0), "num_search_results_nonzero")
        responses = data.get("provider_responses")
        if checks.check(responses is not None, "provider_responses_missing"):
            if (checks.check(type(responses) is list and len(responses) == 1 and type(responses[0]) is dict,
                             "provider_responses_invalid")):
                item = responses[0]
                checks.check("error" not in item, "provider_attempt_error")
                checks.check(type(item.get("status")) is int and item["status"] == 200, "provider_attempt_status")
                checks.check(item.get("endpoint_id") == route["endpoint_id"], "provider_attempt_endpoint")
                checks.check(item.get("provider_name") == route["provider_name"], "provider_attempt_name")
                checks.check(item.get("is_byok") is False, "provider_attempt_byok")
                checks.check(item.get("model_permaslug", route["model"]) in allowed_models, "provider_attempt_model")
        if (valid_prompt and valid_completion and cost is not None
                and not commercial_openrouter_usage_within_budget(route, cost, prompt, completion)):
            checks.check(0 < prompt <= route["max_prompt_tokens"], "native_tokens_prompt_limit")
            checks.check(0 < completion <= route["max_completion_tokens"], "native_tokens_completion_limit")
            checks.check(False, "usage_outside_budget")
        receipt = {
            "endpoint_id": route["endpoint_id"],
            "service_tier": data.get("service_tier") or "default",
            "tier_source": "generation" if data.get("service_tier") else "default",
        }
    if reviewed_test and data.get("latency") is None:
        latency = None
        notes.append("latency_unreported")
    else:
        latency = checks.amount(data, "latency")
    if reviewed_test:
        receipt["receipt_notes"] = tuple(notes)
        if checks.diagnostics is not None:
            checks.diagnostics["receipt_notes"] = list(notes)
    checks.finish()
    return VerifiedOpenRouterGeneration(
        **identity,
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        total_tokens=usage.total_tokens,
        latency_ms=None if latency is None else round(latency),
        finish_reason=finish_reason, reasoning_tokens=reasoning, anomalous_reasoning_tokens=anomaly, **receipt,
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
    checks = _Checks(diagnostics, "lookup")
    checks.check(type(single_get) is bool, "lookup_policy_invalid")
    checks.check(type(api_key) is str and len(api_key) >= 16, "credential_invalid")
    checks.check(safe_provider_generation_id(generation_id), "lookup_generation_id_invalid")
    checks.check(gateway in (None, _PAID_TEST_GATEWAY), "gateway_invalid")
    checks.finish()
    endpoint = _GENERATION_ENDPOINT if gateway is None else f"{_PAID_TEST_GATEWAY}/generation"
    try:
        # Only 404 is eligible for retry; single_get consumes the sole slot even on 404.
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
                    status = response.status_code
                    if type(status) is not int or not 100 <= status <= 599:
                        checks.stop("http_status_invalid")
                    if diagnostics is not None:
                        diagnostics.setdefault("statuses", []).append(status)
                    if status != 404:
                        if status != 200:
                            checks.stop({
                                401: "http_unauthorized", 402: "http_payment_required", 403: "http_forbidden",
                                429: "http_rate_limited", 500: "http_server_error", 502: "http_bad_gateway",
                                503: "http_unavailable", 504: "http_gateway_timeout",
                            }.get(status, "http_status_rejected"))
                        if response.headers.get("content-encoding", "identity").lower() not in {"", "identity"}:
                            checks.stop("content_encoding_rejected")
                        length = response.headers.get("content-length")
                        if length is not None:
                            if not length.isascii() or not length.isdigit():
                                checks.stop("content_length_invalid")
                            digits = length.lstrip("0") or "0"
                            if len(digits) > len(str(_MAX_BODY)) or int(digits) > _MAX_BODY:
                                checks.stop("content_length_oversized")
                        chunks = bytearray()
                        async for chunk in response.aiter_raw():
                            if len(chunks) + len(chunk) > _MAX_BODY:
                                checks.stop("response_oversized")
                            chunks.extend(chunk)
                        if diagnostics is not None:
                            _describe_lookup(chunks, diagnostics)
                        return bytes(chunks)

                if single_get or attempt >= len(_GENERATION_LOOKUP_RETRY_DELAYS):
                    checks.stop("http_not_found")
                await asyncio.sleep(_GENERATION_LOOKUP_RETRY_DELAYS[attempt])
    except ProviderReconciliationUnavailable:
        raise
    except httpx.ConnectTimeout:
        checks.stop("connect_timeout")
    except httpx.ReadTimeout:
        checks.stop("read_timeout")
    except httpx.TimeoutException:
        checks.stop("transport_timeout")
    except TimeoutError:
        checks.stop("lookup_deadline")
    except httpx.ConnectError:
        checks.stop("connection_failed")
    except httpx.ReadError:
        checks.stop("response_read_failed")
    except httpx.ProtocolError:
        checks.stop("protocol_error")
    except httpx.TransportError:
        checks.stop("transport_error")
    except Exception as exc:  # noqa: BLE001 - shield private exception details.
        checks.unexpected(exc)


def configured_openrouter_key() -> str:
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if len(key) < 16:
        raise ProviderReconciliationUnavailable
    return key
