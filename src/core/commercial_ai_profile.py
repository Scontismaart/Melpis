"""Server-only commercial OpenRouter EU ZDR profile and spend-mode policy.

This module is inactive by default. No commercial prices, caps, or provider
routes are hardcoded or enabled unless explicitly configured server-side.
It coexists with the isolated #121 Test contract (``OpenRouterPaidTest``)
without promoting a Test permit into a commercial credential.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from uuid import UUID

import httpx

from src.core.ai_providers import validate_openrouter_upstream
from src.core.cost_policy import (
    _CATALOG_TIMEOUT_SECONDS,
    _catalog_data,
    _catalog_rows,
    _catalog_strings,
    _matches_pin,
    _single_catalog_row,
    is_openrouter_free_model,
)
from src.core.provider_evidence import parse_stored_provider_usd

COMMERCIAL_GATEWAY = "https://eu.openrouter.ai/api/v1"
_MODEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*$")
_MAX_ALLOWED_PROMPT_TOKENS = 32_768
_MAX_ALLOWED_COMPLETION_TOKENS = 4_096
# Conservative framing allowance for chat templates, role delimiters, and
# upstream prompt transformations (e.g. Bedrock envelope overhead).
_BASE_FRAMING_TOKENS = 512
_PER_MESSAGE_FRAMING_TOKENS = 32


def spend_mode() -> str:
    """Read global AI spend mode dynamically on every check (never cached).

    Returns ``'off'``, ``'bounded'``, or ``'stop'``. Any unknown or empty value
    other than unset defaults fail-closed to ``'stop'``.
    """
    raw = os.getenv("MELPIS_AI_SPEND_MODE")
    if raw is None:
        return "off"
    normalized = raw.strip().lower()
    if normalized in {"off", "bounded", "stop"}:
        return normalized
    return "stop"


def is_stop_mode() -> bool:
    """True whenever AI generation is globally halted (stop or invalid mode)."""
    return spend_mode() not in {"off", "bounded"}


def commercial_profile_enabled() -> bool:
    """True only when LLM_COST_POLICY is explicitly set to commercial_bounded."""
    return os.getenv("LLM_COST_POLICY", "free_only").strip().lower() == "commercial_bounded"


def assert_spend_mode_allows_dispatch(*, commercial: bool | None = None) -> None:
    """Fail-closed spend-mode gate checked at open, admission, begin, and dispatch."""
    mode = spend_mode()
    if mode not in {"off", "bounded"}:
        raise RuntimeError("AI generation halted by global stop switch")
    use_commercial = commercial_profile_enabled() if commercial is None else bool(commercial)
    if use_commercial and mode != "bounded":
        raise RuntimeError("Commercial AI profile requires MELPIS_AI_SPEND_MODE=bounded")


_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high"})


@dataclass(frozen=True)
class CommercialOpenRouterConfig:
    """Explicit server-configured commercial EU ZDR route (no invented defaults)."""

    model: str
    upstream: str
    endpoint_id: str
    gateway: str
    prompt_price_usd: Decimal
    completion_price_usd: Decimal
    request_price_usd: Decimal
    max_prompt_tokens: int
    max_completion_tokens: int
    max_cost_usd: Decimal
    reasoning_required: bool = True
    canonical_slug: str | None = None
    cache_write_price_usd: Decimal | None = None
    allow_unused_web_search_price: bool = False
    reasoning_effort: str | None = None

    @property
    def prefixed_model(self) -> str:
        return f"openrouter/{self.model}"

    def provider_options(self) -> dict:
        # OpenRouter max_price expects USD per 1M tokens for prompt/completion
        # and USD per request for request/image.
        return {
            "only": [self.upstream],
            "data_collection": "deny",
            "zdr": True,
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                "prompt": float(self.prompt_price_usd * Decimal("1000000")),
                "completion": float(self.completion_price_usd * Decimal("1000000")),
                "request": float(self.request_price_usd),
                "image": 0,
            },
        }


@dataclass(frozen=True)
class CommercialOpenRouterRoute:
    """Catalog-verified commercial route bound to one request's defensible cost ceiling."""

    config: CommercialOpenRouterConfig
    provider_name: str
    max_prompt_tokens: int
    max_completion_tokens: int
    supported_parameters: frozenset[str]

    @property
    def model(self) -> str:
        return self.config.model

    @property
    def upstream(self) -> str:
        return self.config.upstream

    @property
    def gateway(self) -> str:
        return self.config.gateway

    @property
    def endpoint_id(self) -> str:
        return self.config.endpoint_id

    @property
    def reasoning_required(self) -> bool:
        return self.config.reasoning_required

    def reserved_cost_usd(self) -> Decimal:
        # max_completion_tokens covers both visible output and billable reasoning
        # tokens without double-counting; cache_write_price_usd bounds Azure's
        # cache-write surcharge; request_price_usd covers fixed supplements.
        effective_prompt = max(
            self.config.prompt_price_usd,
            self.config.cache_write_price_usd or Decimal("0"),
        )
        return (
            self.max_prompt_tokens * effective_prompt
            + self.max_completion_tokens * self.config.completion_price_usd
            + self.config.request_price_usd
        )

    def metadata(self) -> dict:
        reserve = self.reserved_cost_usd()
        if not 0 < reserve <= self.config.max_cost_usd:
            raise RuntimeError("Commercial request exceeds authorized per-attempt cost bound")
        data = {
            "profile": "commercial",
            "model": self.config.model,
            "upstream": self.config.upstream,
            "endpoint_id": self.config.endpoint_id,
            "provider_name": self.provider_name,
            "gateway": self.config.gateway,
            "data_region": "europe",
            "max_cost_usd": format(reserve, "f"),
            "attempt_cap_usd": format(self.config.max_cost_usd, "f"),
            "reserved_cost_usd": format(reserve, "f"),
            "prompt_price_usd": format(self.config.prompt_price_usd, "f"),
            "completion_price_usd": format(self.config.completion_price_usd, "f"),
            "request_price_usd": format(self.config.request_price_usd, "f"),
            "max_prompt_tokens": self.max_prompt_tokens,
            "max_completion_tokens": self.max_completion_tokens,
            "reasoning_required": self.config.reasoning_required,
        }
        if self.config.canonical_slug is not None:
            data["canonical_slug"] = self.config.canonical_slug
        if self.config.cache_write_price_usd is not None:
            data["cache_write_price_usd"] = format(self.config.cache_write_price_usd, "f")
        return data

    def require_parameters(self, *names: str) -> None:
        if not self.supported_parameters.issuperset(names):
            raise RuntimeError("Commercial OpenRouter endpoint does not support required parameters")


def _parse_positive_int(env_name: str, *, maximum: int, env: dict[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    raw = str(source.get(env_name) or "").strip()
    if not raw.isascii() or not raw.isdigit():
        raise RuntimeError(f"{env_name} must be a positive integer")
    value = int(raw)
    if not 1 <= value <= maximum:
        raise RuntimeError(f"{env_name} out of authorized bounds")
    return value


def _parse_usd(env_name: str, *, allow_zero: bool = False, env: dict[str, str] | None = None) -> Decimal:
    source = os.environ if env is None else env
    raw = str(source.get(env_name) or "").strip()
    if not raw:
        if allow_zero:
            return Decimal("0")
        raise RuntimeError(f"{env_name} is required for commercial AI profile")
    try:
        value = parse_stored_provider_usd(raw)
    except ValueError as exc:
        raise RuntimeError(f"{env_name} is not a valid decimal USD amount") from exc
    if not allow_zero and value <= 0:
        raise RuntimeError(f"{env_name} must be positive")
    return value


def load_commercial_openrouter_config(env: dict[str, str] | None = None) -> CommercialOpenRouterConfig:
    """Load and validate server-only commercial route configuration fail-closed."""
    source = os.environ if env is None else env
    raw_model = str(source.get("OPENROUTER_COMMERCIAL_MODEL") or "").strip()
    model = raw_model.removeprefix("openrouter/")
    if (not model or is_openrouter_free_model(f"openrouter/{model}") or model.endswith(":free")
            or not _MODEL_SLUG_RE.fullmatch(model)):
        raise RuntimeError("OPENROUTER_COMMERCIAL_MODEL must be an exact non-free model slug")

    raw_upstream = str(source.get("OPENROUTER_COMMERCIAL_UPSTREAM") or "").strip()
    upstream = validate_openrouter_upstream(raw_upstream)

    endpoint_id = str(source.get("OPENROUTER_COMMERCIAL_ENDPOINT_ID") or "").strip()
    try:
        parsed_ep = UUID(endpoint_id)
        if not parsed_ep.int or str(parsed_ep) != endpoint_id:
            raise ValueError
    except ValueError:
        raise RuntimeError("OPENROUTER_COMMERCIAL_ENDPOINT_ID must be a canonical UUID") from None

    gateway = str(source.get("OPENROUTER_COMMERCIAL_GATEWAY") or "").strip().rstrip("/")
    if gateway != COMMERCIAL_GATEWAY:
        raise RuntimeError("OPENROUTER_COMMERCIAL_GATEWAY must be the regional EU OpenRouter gateway")

    prompt_price = _parse_usd("OPENROUTER_COMMERCIAL_PROMPT_PRICE_USD", env=source)
    completion_price = _parse_usd("OPENROUTER_COMMERCIAL_COMPLETION_PRICE_USD", env=source)
    request_price = _parse_usd("OPENROUTER_COMMERCIAL_REQUEST_PRICE_USD", allow_zero=True, env=source)
    if any(p > Decimal("1") or p.as_tuple().exponent < -12 for p in (prompt_price, completion_price, request_price)):
        raise RuntimeError("Commercial OpenRouter tariff pin out of bounds")

    max_prompt = _parse_positive_int("OPENROUTER_COMMERCIAL_MAX_PROMPT_TOKENS", maximum=_MAX_ALLOWED_PROMPT_TOKENS, env=source)
    max_completion = _parse_positive_int("OPENROUTER_COMMERCIAL_MAX_COMPLETION_TOKENS", maximum=_MAX_ALLOWED_COMPLETION_TOKENS, env=source)
    max_cost = _parse_usd("OPENROUTER_COMMERCIAL_MAX_COST_USD", env=source)

    raw_reasoning = str(source.get("OPENROUTER_COMMERCIAL_REASONING_REQUIRED", "true")).strip().lower()
    if raw_reasoning not in {"true", "false"}:
        raise RuntimeError("OPENROUTER_COMMERCIAL_REASONING_REQUIRED must be true or false")
    reasoning_required = raw_reasoning == "true"

    raw_slug = str(source.get("OPENROUTER_COMMERCIAL_CANONICAL_SLUG") or "").strip()
    canonical_slug: str | None = None
    if raw_slug:
        slug_val = raw_slug.removeprefix("openrouter/")
        if (is_openrouter_free_model(f"openrouter/{slug_val}") or slug_val.endswith(":free")
                or not _MODEL_SLUG_RE.fullmatch(slug_val)):
            raise RuntimeError("OPENROUTER_COMMERCIAL_CANONICAL_SLUG must be an exact non-free model slug")
        canonical_slug = slug_val

    raw_cache_write = str(source.get("OPENROUTER_COMMERCIAL_CACHE_WRITE_PRICE_USD") or "").strip()
    cache_write_price: Decimal | None = None
    if raw_cache_write:
        cache_write_price = _parse_usd("OPENROUTER_COMMERCIAL_CACHE_WRITE_PRICE_USD", allow_zero=True, env=source)
        if cache_write_price > Decimal("1") or cache_write_price.as_tuple().exponent < -12:
            raise RuntimeError("OPENROUTER_COMMERCIAL_CACHE_WRITE_PRICE_USD out of bounds")

    raw_allow_ws = str(source.get("OPENROUTER_COMMERCIAL_ALLOW_UNUSED_WEB_SEARCH_PRICE", "false")).strip().lower()
    if raw_allow_ws not in {"true", "false"}:
        raise RuntimeError("OPENROUTER_COMMERCIAL_ALLOW_UNUSED_WEB_SEARCH_PRICE must be true or false")
    allow_unused_ws = raw_allow_ws == "true"

    raw_effort = str(source.get("OPENROUTER_COMMERCIAL_REASONING_EFFORT") or "").strip().lower()
    reasoning_effort: str | None = None
    if raw_effort:
        if raw_effort not in _REASONING_EFFORTS:
            raise RuntimeError("OPENROUTER_COMMERCIAL_REASONING_EFFORT is not supported")
        reasoning_effort = raw_effort

    effective_prompt = max(prompt_price, cache_write_price or Decimal("0"))
    min_possible = effective_prompt + completion_price + request_price
    if max_cost < min_possible:
        raise RuntimeError("OPENROUTER_COMMERCIAL_MAX_COST_USD cannot cover a minimal request")

    return CommercialOpenRouterConfig(
        model=model,
        upstream=upstream,
        endpoint_id=endpoint_id,
        gateway=gateway,
        prompt_price_usd=prompt_price,
        completion_price_usd=completion_price,
        request_price_usd=request_price,
        max_prompt_tokens=max_prompt,
        max_completion_tokens=max_completion,
        max_cost_usd=max_cost,
        reasoning_required=reasoning_required,
        canonical_slug=canonical_slug,
        cache_write_price_usd=cache_write_price,
        allow_unused_web_search_price=allow_unused_ws,
        reasoning_effort=reasoning_effort,
    )


def compute_commercial_input_bound(
    messages: list[dict[str, str]],
    *,
    tools: list | None = None,
    extra_framing_tokens: int = _BASE_FRAMING_TOKENS,
) -> int:
    """Compute a mathematically defensible upper bound on billable input tokens.

    In byte-level BPE tokenizers each UTF-8 byte maps to at most 1 token.
    Adding full serialized byte length of all messages and optional tool
    definitions plus explicit framing overhead bounds prompt transformations
    without relying on fragile local tokenizer approximations.
    """
    if type(messages) is not list or not messages:
        raise RuntimeError("Commercial dispatch requires non-empty messages")
    total_bytes = 0
    for item in messages:
        if type(item) is not dict or type(item.get("content")) is not str or type(item.get("role")) is not str:
            raise RuntimeError("Invalid message structure for commercial token bound")
        total_bytes += len(item["role"].encode("utf-8")) + len(item["content"].encode("utf-8"))
    if tools:
        serialized_tools = json.dumps(tools, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        total_bytes += len(serialized_tools.encode("utf-8"))
    framing = max(0, int(extra_framing_tokens)) + _PER_MESSAGE_FRAMING_TOKENS * len(messages)
    return total_bytes + framing


def _catalog_price(value) -> Decimal:
    if type(value) not in {str, int, Decimal}:
        raise ValueError("Invalid catalog price")
    if type(value) is str and (len(value) > 96
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value)):
        raise ValueError("Invalid catalog price")
    result = Decimal(value)
    if not result.is_finite() or result.is_signed():
        raise ValueError("Invalid catalog price")
    return result


def _verify_commercial_prices(row: dict, config: CommercialOpenRouterConfig, *, pin_exact: bool) -> None:
    raw = row["pricing"]
    if type(raw) is not dict or not {"prompt", "completion"} <= raw.keys():
        raise ValueError("Missing pricing")
    if "overrides" in raw:
        overrides = raw["overrides"]
        if type(overrides) is not list:
            raise ValueError("Invalid pricing overrides")
        for item in overrides:
            if (type(item) is not dict
                    or type(item.get("min_prompt_tokens")) is not int
                    or item["min_prompt_tokens"] <= config.max_prompt_tokens):
                raise ValueError("Reachable pricing override is not authorized")
    prices = {key: _catalog_price(value) for key, value in raw.items() if key != "overrides"}
    for key, value in prices.items():
        if key in {"prompt", "completion", "request"}:
            continue
        if key == "discount":
            if value != 0:
                raise ValueError("Unauthorized commercial price supplement")
            continue
        if key == "input_cache_read":
            if value == 0 or (config.cache_write_price_usd is not None and 0 <= value <= config.prompt_price_usd):
                continue
            raise ValueError("Unauthorized commercial price supplement")
        if key == "input_cache_write":
            if value == 0:
                continue
            if config.cache_write_price_usd is not None and (not pin_exact or value == config.cache_write_price_usd):
                continue
            raise ValueError("Unauthorized commercial price supplement")
        if key == "web_search":
            if value == 0 or (config.allow_unused_web_search_price is True and value <= Decimal("1")):
                continue
            raise ValueError("Unauthorized commercial price supplement")
        if value != 0:
            raise ValueError("Unauthorized commercial price supplement")
    req_price = prices.get("request", Decimal("0"))
    if pin_exact:
        if (prices["prompt"] != config.prompt_price_usd
                or prices["completion"] != config.completion_price_usd
                or req_price != config.request_price_usd):
            raise ValueError("Commercial endpoint prices changed")


def verify_commercial_dispatch(
    config: CommercialOpenRouterConfig,
    api_key: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    *,
    tools: list | None = None,
) -> CommercialOpenRouterRoute:
    """Verify exact EU ZDR commercial route, prices, and defensible token/cost bounds before network."""
    assert_spend_mode_allows_dispatch(commercial=True)
    if type(config) is not CommercialOpenRouterConfig:
        raise RuntimeError("Invalid commercial OpenRouter configuration")
    if type(api_key) is not str or len(api_key) < 16:
        raise RuntimeError("Commercial OpenRouter API key missing or invalid")
    if type(max_tokens) is not int or not 1 <= max_tokens <= config.max_completion_tokens:
        raise RuntimeError("Commercial request exceeds authorized completion token ceiling")

    input_bound = compute_commercial_input_bound(messages, tools=tools)
    if not 1 <= input_bound <= config.max_prompt_tokens:
        raise RuntimeError("Commercial prompt exceeds authorized input token ceiling")

    effective_prompt = max(config.prompt_price_usd, config.cache_write_price_usd or Decimal("0"))
    estimated_max = (
        input_bound * effective_prompt
        + max_tokens * config.completion_price_usd
        + config.request_price_usd
    )
    if not 0 < estimated_max <= config.max_cost_usd:
        raise RuntimeError("Commercial request exceeds authorized per-attempt USD bound")

    try:
        with httpx.Client(
            verify=True, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(_CATALOG_TIMEOUT_SECONDS, connect=3.0),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-cache",
            },
        ) as client:
            models = _catalog_rows(_catalog_data(client, "/models/user", gateway=config.gateway))
            entry = _single_catalog_row([row for row in models if row.get("id") == config.model])
            expected_slug = config.canonical_slug or config.model
            if (entry.get("canonical_slug", config.model) != expected_slug
                    or "/api/v1/chat/completions" not in _catalog_strings(entry, "endpoints")
                    or "text" not in _catalog_strings(entry["architecture"], "input_modalities")
                    or "text" not in _catalog_strings(entry["architecture"], "output_modalities")):
                raise ValueError("Commercial model is not the exact text chat SKU")
            _verify_commercial_prices(entry, config, pin_exact=False)

            endpoints = _catalog_data(client, f"/models/{config.model}/endpoints", gateway=config.gateway)
            if endpoints["id"] != config.model:
                raise ValueError("Endpoint catalog names another model")
            endpoint = _single_catalog_row([
                row for row in _catalog_rows(endpoints["endpoints"]) if _matches_pin(row, config.upstream)
            ])
            registry = _catalog_rows(_catalog_data(client, "/endpoints/zdr", gateway=config.gateway))
            zdr_endpoint = _single_catalog_row([
                row for row in registry
                if row.get("model_id") == config.model and _matches_pin(row, config.upstream)
            ])

        for row in (endpoint, zdr_endpoint):
            if (row["tag"] != config.upstream
                    or row.get("model_id") != config.model
                    or type(row.get("status")) is not int or row["status"] != 0
                    or row.get("service_tier") not in (None, "default")):
                raise ValueError("Commercial endpoint is not an available exact pin")
            identities = {row[name] for name in ("id", "endpoint_id") if name in row}
            # Public endpoint and ZDR catalogs identify the unique route by
            # model + exact regional tag, and may omit the receipt UUID.
            # Never accept an explicit mismatch, null or conflicting aliases.
            # Settlement still requires the configured UUID on the receipt.
            if identities and identities != {config.endpoint_id}:
                raise ValueError("Commercial endpoint ID mismatch")
            _verify_commercial_prices(row, config, pin_exact=True)

        provider_name = endpoint.get("provider_name")
        if (type(provider_name) is not str
                or not re.fullmatch(r"[ -~]{1,128}", provider_name)
                or not provider_name.strip()
                or provider_name != zdr_endpoint.get("provider_name")
                or zdr_endpoint.get("safety_retention") is not False
                or endpoint.get("safety_retention", False) is not False):
            raise ValueError("Strict ZDR and provider identity are not established")

        supported = (
            _catalog_strings(endpoint, "supported_parameters")
            & _catalog_strings(zdr_endpoint, "supported_parameters")
        )
        route = CommercialOpenRouterRoute(
            config=config,
            provider_name=provider_name,
            max_prompt_tokens=input_bound,
            max_completion_tokens=max_tokens,
            supported_parameters=supported,
        )
        if not ({"max_tokens", "max_completion_tokens"} & route.supported_parameters):
            raise RuntimeError("Commercial OpenRouter endpoint does not support completion token limit")
        if config.reasoning_effort is not None and not ({"reasoning", "reasoning_effort"} & route.supported_parameters):
            raise RuntimeError("Commercial OpenRouter endpoint does not support reasoning effort")
        return route
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, InvalidOperation, RecursionError):
        raise RuntimeError("The exact commercial OpenRouter EU ZDR endpoint could not be verified") from None
