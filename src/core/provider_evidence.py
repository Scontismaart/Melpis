"""Verification contract for immutable administrative A03 evidence.

The production application intentionally has no default evidence-store client.
An explicitly configured, tenant-scoped store must implement this interface
and guarantee immutable/WORM objects before the recovery routes can proceed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol

_ISSUER = object()
_OBJECT_ID = re.compile(r"^a03e_[0-9a-f]{32}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_VERSION_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_PROVIDER_REF = re.compile(r"^(?:acct|req)_[A-Za-z0-9_-]{8,96}$")
_CORRELATION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_PROVIDER_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
_PROVIDER_GENERATION_ID = re.compile(r"^gen-[0-9A-Za-z-]{1,120}$")
_MAX_EVIDENCE_BYTES = 16 * 1024
_SECRETISH = re.compile(
    r"(?i)(?:\bBearer\s+|\b(?:sk|gsk|rk|pk|whsec|xox[baprs])[-_][A-Za-z0-9_-]{8,}|"
    r"eyJ[A-Za-z0-9_-]{20,}\.?[A-Za-z0-9_-]*\.?[A-Za-z0-9_-]*)"
)
_PROVIDER_ACCOUNT_ENV = {
    "groq": "GROQ_PROVIDER_ACCOUNT_REF",
    "openrouter": "OPENROUTER_PROVIDER_ACCOUNT_REF",
}
_PROVIDERS = frozenset(_PROVIDER_ACCOUNT_ENV)
_EXPECTED_FIELDS = frozenset({
    "schema_version", "attempt_id", "provider", "provider_account_ref",
    "provider_correlation_id", "provider_request_id", "provider_event_at",
    "terminal", "outcome", "actual_model",
    "prompt_tokens", "completion_tokens", "total_tokens",
})


class EvidenceUnavailable(Exception):
    """The authorized immutable evidence store is unavailable or unconfigured."""


class ImmutableEvidenceStore(Protocol):
    async def read_immutable(
        self, organization_id: uuid.UUID, object_id: str,
    ) -> ImmutableEvidenceBlob | None:
        """Read exact bytes and immutable-retention metadata for a tenant object."""


@dataclass(frozen=True, slots=True, repr=False)
class ImmutableEvidenceBlob:
    data: bytes
    version_id: str
    retention_mode: str
    retained_until: datetime

    def __repr__(self):
        return "ImmutableEvidenceBlob(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedProviderEvidence:
    object_id: str
    object_version_id: str
    sha256: str
    attempt_id: uuid.UUID
    provider: str
    provider_correlation_id: str
    provider_request_id: str
    provider_event_at: datetime
    outcome: str
    actual_model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    _issuer: object = field(default=None, repr=False, compare=False)

    def __repr__(self):
        return "VerifiedProviderEvidence(<verified>)"


def validate_attestations(attestations: dict) -> None:
    required = {
        "provider_account_and_request_verified",
        "terminal_outcome_verified",
        "metrics_verified",
    }
    if (type(attestations) is not dict or set(attestations) != required
            or any(type(value) is not bool or value is not True for value in attestations.values())):
        raise ValueError("Independent provider evidence attestations are required")


def unique_provider_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate evidence field")
        result[key] = value
    return result


def reject_provider_json_constant(_value):
    raise ValueError("Invalid provider JSON constant")


def parse_provider_usd(value) -> Decimal:
    """Accept an exact JSON number without rounding provider spend."""
    if type(value) not in {int, Decimal}:
        raise ValueError("Provider cost is not an exact number")
    amount = Decimal(value)
    if not amount.is_finite() or amount.is_signed():
        raise ValueError("Invalid provider cost")
    parts = amount.as_tuple()
    if len(parts.digits) > 128 or abs(parts.exponent) > 128 or amount.adjusted() > 12:
        raise ValueError("Provider cost exceeds receipt limits")
    return amount


def parse_stored_provider_usd(value) -> Decimal:
    if type(value) is not str or not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,128})?", value):
        raise ValueError("Invalid stored provider cost")
    return parse_provider_usd(Decimal(value))


def openrouter_key_binding(api_key: str, attempt_id: uuid.UUID) -> str:
    """Compare credentials for one attempt without retaining a secret or cross-tenant identifier."""
    context = b"melpis/openrouter/dispatch/v1/" + attempt_id.bytes
    return hmac.digest(api_key.encode("utf-8"), context, "sha256").hex()


def openrouter_route_sha256(route: dict) -> str:
    snapshot = json.dumps(route, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(snapshot.encode("utf-8")).hexdigest()


def openrouter_cost_contract_required(metadata: dict) -> bool:
    model = metadata.get("requested_model")
    return metadata.get("provider") == "openrouter" and (
        "openrouter_free_route" in metadata or (type(model) is str and model.endswith(":free"))
    )


def openrouter_paid_contract_required(metadata: dict) -> bool:
    return "openrouter_paid_test_route" in metadata


def openrouter_commercial_contract_required(metadata: dict) -> bool:
    return "openrouter_commercial_route" in metadata


def verified_commercial_route(metadata: dict) -> dict | None:
    """Validate the stored commercial EU ZDR route snapshot without trusting current env."""
    route = metadata.get("openrouter_commercial_route")
    model = metadata.get("requested_model")
    required_keys = {
        "profile", "model", "upstream", "endpoint_id", "provider_name",
        "gateway", "data_region", "max_cost_usd", "attempt_cap_usd",
        "reserved_cost_usd", "prompt_price_usd", "completion_price_usd",
        "request_price_usd", "max_prompt_tokens", "max_completion_tokens",
        "reasoning_required", "key_binding",
    }
    optional_keys = {"canonical_slug", "cache_write_price_usd"}
    if (metadata.get("provider") != "openrouter"
            or "openrouter_paid_test_route" in metadata
            or "openrouter_free_route" in metadata
            or type(model) is not str or not model.startswith("openrouter/") or model.endswith(":free")
            or type(route) is not dict
            or not (required_keys <= set(route) <= required_keys | optional_keys)):
        return None
    if "canonical_slug" in route:
        slug = route["canonical_slug"]
        if (type(slug) is not str or slug.endswith(":free")
                or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*", slug)):
            return None
    if (route["profile"] != "commercial"
            or route["model"] != model.removeprefix("openrouter/")
            or route["model"].endswith(":free")
            or route["gateway"] != "https://eu.openrouter.ai/api/v1"
            or route["data_region"] != "europe"
            or type(route["upstream"]) is not str
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]*(?:/[a-z0-9][a-z0-9-]*)?", route["upstream"])
            or type(route["provider_name"]) is not str
            or not re.fullmatch(r"[ -~]{1,128}", route["provider_name"])
            or not route["provider_name"].strip()
            or type(route["reasoning_required"]) is not bool
            or type(route["max_prompt_tokens"]) is not int
            or not 1 <= route["max_prompt_tokens"] <= 32_768
            or type(route["max_completion_tokens"]) is not int
            or not 1 <= route["max_completion_tokens"] <= 4_096
            or type(route["key_binding"]) is not str or not _SHA256.fullmatch(route["key_binding"])):
        return None
    try:
        endpoint_uuid = uuid.UUID(route["endpoint_id"])
        if not endpoint_uuid.int or str(endpoint_uuid) != route["endpoint_id"]:
            return None
        prompt_price = parse_stored_provider_usd(route["prompt_price_usd"])
        completion_price = parse_stored_provider_usd(route["completion_price_usd"])
        request_price = parse_stored_provider_usd(route["request_price_usd"])
        cache_write_price = Decimal("0")
        if "cache_write_price_usd" in route:
            cache_write_price = parse_stored_provider_usd(route["cache_write_price_usd"])
            if not 0 <= cache_write_price <= 1 or cache_write_price.as_tuple().exponent < -12:
                return None
        reserved = parse_stored_provider_usd(route["reserved_cost_usd"])
        max_cost = parse_stored_provider_usd(route["max_cost_usd"])
        attempt_cap = parse_stored_provider_usd(route["attempt_cap_usd"])
        if (not 0 < prompt_price <= 1 or prompt_price.as_tuple().exponent < -12
                or not 0 < completion_price <= 1 or completion_price.as_tuple().exponent < -12
                or not 0 <= request_price <= 1 or request_price.as_tuple().exponent < -12):
            return None
        effective_prompt = max(prompt_price, cache_write_price)
        expected = (
            effective_prompt * route["max_prompt_tokens"]
            + completion_price * route["max_completion_tokens"]
            + request_price
        )
        if not (0 < reserved == expected == max_cost <= attempt_cap):
            return None
    except (AttributeError, TypeError, ValueError):
        return None
    return route.copy()


def commercial_openrouter_usage_within_budget(route: dict, cost: Decimal, prompt: int, completion: int) -> bool:
    return (0 < cost <= parse_stored_provider_usd(route["reserved_cost_usd"])
            and 0 < prompt <= route["max_prompt_tokens"]
            and 0 < completion <= route["max_completion_tokens"])


def verified_paid_route(metadata: dict) -> dict | None:
    """Validate the stored one-shot budget and route without current configuration."""
    from src.core.openrouter_paid_test import (
        BEDROCK_ENDPOINT_ID, GATEWAY, MAX_COMPLETION_TOKENS, MAX_PROMPT_TOKENS, MODEL, UPSTREAM,
    )

    route = metadata.get("openrouter_paid_test_route")
    if (metadata.get("provider") != "openrouter" or metadata.get("task_type") != "simulator"
            or metadata.get("requested_model") != f"openrouter/{MODEL}"
            or type(route) is not dict or (set(route) - {"experimental", "endpoint_id"}) != {
                "model", "upstream", "provider_name", "gateway", "max_cost_usd",
                "reserved_cost_usd", "prompt_price_usd", "completion_price_usd",
                "max_prompt_tokens", "max_completion_tokens", "reasoning_required",
                "key_binding", "workspace_id", "run_id", "owner_auth_user_id",
            } or ("experimental" in route and route["experimental"] is not True)):
        return None
    if "endpoint_id" in route and (
            route.get("experimental") is not True or route["endpoint_id"] != BEDROCK_ENDPOINT_ID):
        return None
    if (route["model"] != MODEL or route["upstream"] != UPSTREAM
            or route["provider_name"] != "Amazon Bedrock"
            or route["gateway"] != GATEWAY
            or route["max_cost_usd"] != "0.01" or route["reasoning_required"] is not True
            or type(route["max_prompt_tokens"]) is not int or not 1 <= route["max_prompt_tokens"] <= MAX_PROMPT_TOKENS
            or type(route["max_completion_tokens"]) is not int
            or not 1 <= route["max_completion_tokens"] <= MAX_COMPLETION_TOKENS
            or type(route["key_binding"]) is not str or not _SHA256.fullmatch(route["key_binding"])
            or type(route["workspace_id"]) is not str
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{2,127}", route["workspace_id"])):
        return None
    try:
        for field in ("run_id", "owner_auth_user_id"):
            identifier = uuid.UUID(route[field])
            if not identifier.int or str(identifier) != route[field]:
                return None
        prices = [parse_stored_provider_usd(route[key]) for key in ("prompt_price_usd", "completion_price_usd")]
        reserved = parse_stored_provider_usd(route["reserved_cost_usd"])
        if any(not 0 < price <= 1 or price.as_tuple().exponent < -12 for price in prices):
            return None
        expected = prices[0] * route["max_prompt_tokens"] + prices[1] * route["max_completion_tokens"]
        if not 0 < reserved == expected <= Decimal("0.01"):
            return None
    except (AttributeError, TypeError, ValueError):
        return None
    return route.copy()


def paid_openrouter_usage_within_budget(route: dict, cost: Decimal, prompt: int, completion: int) -> bool:
    return (0 < cost <= parse_stored_provider_usd(route["reserved_cost_usd"])
            and 0 < prompt <= route["max_prompt_tokens"]
            and 0 < completion <= route["max_completion_tokens"])


def paid_openrouter_recovery_scope(permit, route, organization_id, actor_id, attempt_id) -> bool:
    from src.core.openrouter_paid_test import OpenRouterPaidTest

    return (type(permit) is OpenRouterPaidTest and route is not None
            and permit.permits(organization_id, actor_id, simulator=True)
            and str(actor_id) == route["owner_auth_user_id"] and str(permit.run_id) == route["run_id"]
            and permit.workspace_id == route["workspace_id"]
            and permit.experimental is route.get("experimental", False)
            and hmac.compare_digest(route["key_binding"], openrouter_key_binding(permit.api_key, attempt_id)))


def verified_free_route(metadata: dict) -> dict | None:
    """Read the immutable authorization snapshot. Never reconstruct legacy bindings."""
    route = metadata.get("openrouter_free_route")
    model = metadata.get("requested_model")
    if (metadata.get("provider") != "openrouter" or type(model) is not str
            or type(route) is not dict or set(route) != {
                "model", "upstream", "provider_name", "gateway", "max_cost_usd", "key_binding",
                "reasoning_required",
            }):
        return None
    if (route["model"] != model.removeprefix("openrouter/") or not model.endswith(":free")
            or route["gateway"] != "https://openrouter.ai/api/v1" or route["max_cost_usd"] != "0"
            or type(route["reasoning_required"]) is not bool
            or type(route["upstream"]) is not str
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]*(?:/[a-z0-9][a-z0-9-]*)?", route["upstream"])
            or type(route["provider_name"]) is not str
            or not re.fullmatch(r"[ -~]{1,128}", route["provider_name"])
            or type(route["key_binding"]) is not str or not _SHA256.fullmatch(route["key_binding"])):
        return None
    return route.copy()


async def verify_provider_evidence(
    store: ImmutableEvidenceStore | None,
    organization_id: uuid.UUID,
    object_id: str,
    expected_sha256: str,
    attempt_id: uuid.UUID,
    provider: str | None = None,
) -> VerifiedProviderEvidence:
    """Fetch and validate immutable evidence; never persist its contents/refs."""
    if store is None:
        raise EvidenceUnavailable
    if (type(object_id) is not str or not _OBJECT_ID.fullmatch(object_id)
            or type(expected_sha256) is not str or not _SHA256.fullmatch(expected_sha256)):
        raise ValueError("Invalid immutable evidence identifier or digest")
    blob = await store.read_immutable(organization_id, object_id)
    if type(blob) is not ImmutableEvidenceBlob:
        raise EvidenceUnavailable
    if type(blob.data) is not bytes or not blob.data or len(blob.data) > _MAX_EVIDENCE_BYTES:
        raise ValueError("Immutable evidence artifact is empty or exceeds the size limit")
    if (type(blob.data) is not bytes or type(blob.version_id) is not str
            or not _VERSION_ID.fullmatch(blob.version_id)
            or blob.retention_mode != "compliance"
            or not isinstance(blob.retained_until, datetime)
            or blob.retained_until.tzinfo is None
            or blob.retained_until.astimezone(timezone.utc)
            < datetime.now(timezone.utc) + timedelta(days=90)):
        raise EvidenceUnavailable
    digest = hashlib.sha256(blob.data).hexdigest()
    if not hmac.compare_digest(digest, expected_sha256):
        raise ValueError("Immutable evidence digest mismatch")
    try:
        payload = json.loads(blob.data, object_pairs_hook=unique_provider_json_object,
                             parse_constant=reject_provider_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise ValueError("Invalid immutable evidence artifact") from None
    if type(payload) is not dict or set(payload) != _EXPECTED_FIELDS:
        raise ValueError("Invalid immutable evidence fields")
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
        raise ValueError("Unsupported immutable evidence version")
    try:
        payload_attempt_id = uuid.UUID(payload["attempt_id"])
    except (TypeError, ValueError, AttributeError):
        raise ValueError("Invalid provider attempt evidence") from None
    payload_provider = payload["provider"]
    if (payload_attempt_id != attempt_id or payload_provider not in _PROVIDERS
            or (provider is not None and payload_provider != provider)
            or payload["terminal"] is not True):
        raise ValueError("Evidence does not match a terminal provider attempt")
    expected_account_ref = os.getenv(_PROVIDER_ACCOUNT_ENV[payload_provider], "").strip()
    if (not expected_account_ref or not _PROVIDER_REF.fullmatch(expected_account_ref)
            or _SECRETISH.search(expected_account_ref)):
        raise EvidenceUnavailable
    account_ref = payload["provider_account_ref"]
    request_ref = payload["provider_correlation_id"]
    provider_request_id = payload["provider_request_id"]
    if (type(account_ref) is not str or not _PROVIDER_REF.fullmatch(account_ref)
            or type(request_ref) is not str or not _CORRELATION_ID.fullmatch(request_ref)
            or _SECRETISH.search(account_ref) or _SECRETISH.search(request_ref)
            or type(provider_request_id) is not str
            or not _PROVIDER_REQUEST_ID.fullmatch(provider_request_id)
            or _SECRETISH.search(provider_request_id)):
        raise ValueError("Provider references are malformed or secret-like")
    if not hmac.compare_digest(account_ref, expected_account_ref):
        raise ValueError("Provider account evidence does not match trusted configuration")
    if request_ref != str(attempt_id):
        raise ValueError("Provider correlation does not match the Melpis attempt")
    try:
        provider_event_at = datetime.fromisoformat(payload["provider_event_at"])
    except (TypeError, ValueError):
        raise ValueError("Provider event timestamp is required") from None
    if provider_event_at.tzinfo is None:
        raise ValueError("Provider event timestamp must include a timezone")
    provider_event_at = provider_event_at.astimezone(timezone.utc)

    outcome = payload["outcome"]
    if outcome == "provider_usage_confirmed":
        model = payload["actual_model"]
        counts = (payload["prompt_tokens"], payload["completion_tokens"], payload["total_tokens"])
        if (type(model) is not str or not 1 <= len(model) <= 256 or _SECRETISH.search(model)
                or any(type(value) is not int or value < 0 or value > 10_000_000 for value in counts)
                or counts[0] + counts[1] != counts[2]):
            raise ValueError("Exact provider metrics are required")
    elif outcome == "provider_confirms_not_billed":
        if (payload["actual_model"] is not None
                or any(payload[key] is not None for key in (
                    "prompt_tokens", "completion_tokens", "total_tokens"))):
            raise ValueError("No-bill evidence cannot claim provider metrics")
        model = None
        counts = (None, None, None)
    else:
        raise ValueError("Provider evidence must state an explicit terminal outcome")
    return VerifiedProviderEvidence(
        object_id=object_id, object_version_id=blob.version_id, sha256=digest,
        attempt_id=attempt_id, provider=payload_provider,
        provider_correlation_id=request_ref, provider_request_id=provider_request_id,
        provider_event_at=provider_event_at,
        outcome=outcome, actual_model=model, prompt_tokens=counts[0],
        completion_tokens=counts[1], total_tokens=counts[2], _issuer=_ISSUER,
    )


def is_verified_provider_evidence(value) -> bool:
    return type(value) is VerifiedProviderEvidence and value._issuer is _ISSUER


def safe_provider_request_id(value) -> bool:
    return (type(value) is str and _PROVIDER_REQUEST_ID.fullmatch(value) is not None
            and _SECRETISH.search(value) is None)


def safe_provider_generation_id(value) -> bool:
    """OpenRouter generation IDs are a separate namespace from request IDs."""
    return (type(value) is str and _PROVIDER_GENERATION_ID.fullmatch(value) is not None
            and _SECRETISH.search(value) is None)


OPENROUTER_ERROR_TYPES = frozenset({
    "context_length_exceeded", "max_tokens_exceeded", "token_limit_exceeded", "string_too_long",
    "authentication", "permission_denied", "payment_required", "rate_limit_exceeded",
    "provider_overloaded", "provider_unavailable", "invalid_request", "invalid_prompt",
    "not_found", "precondition_failed", "payload_too_large", "unprocessable",
    "content_policy_violation", "refusal", "invalid_image", "image_too_large",
    "image_too_small", "unsupported_image_format", "image_not_found", "image_download_failed",
    "server", "timeout", "unmapped",
})


@dataclass(frozen=True)
class ProviderHttpDiagnostic:
    """Small, fixed diagnostic vocabulary. Never contains provider prose."""

    status: int
    body_state: str = "unreadable"
    error_status: int | None = None
    reason: str | None = None
    identifier_conflict: bool = False
    error_type: str | None = None
    routing_attempt: int | None = None

    def as_metadata(self) -> dict:
        if (
            type(self.status) is not int or not 400 <= self.status <= 599
            or self.body_state not in (
                "unreadable", "unsupported", "oversized", "empty", "malformed", "json",
            )
            or (self.error_status is not None
                and (type(self.error_status) is not int or not 400 <= self.error_status <= 599))
            or self.reason not in (None, "stop_sequences_unsupported")
            or type(self.identifier_conflict) is not bool
            or (self.error_type is not None
                and (type(self.error_type) is not str or self.error_type not in OPENROUTER_ERROR_TYPES))
            or (self.routing_attempt is not None
                and (type(self.routing_attempt) is not int or not 0 <= self.routing_attempt <= 32))
        ):
            raise ValueError("Invalid provider HTTP diagnostic")
        return {
            "status": self.status,
            "body_state": self.body_state,
            "error_status": self.error_status,
            "reason": self.reason,
            "identifier_conflict": self.identifier_conflict,
            "error_type": self.error_type,
            "routing_attempt": self.routing_attempt,
        }
