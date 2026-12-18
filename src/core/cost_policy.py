"""Fail-closed controls for the zero-euro launch profile.

An API key does not reveal whether an account is paid. The operator must verify
the Groq FREE organization in its console before explicitly confirming it here.
Exhaustion must yield an error/escalation; it must never select a paid fallback.
"""

import json
import os
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import httpx

from src.core.ai_providers import OPENROUTER_GATEWAY, validate_openrouter_upstream
from src.core.provider_evidence import reject_provider_json_constant, unique_provider_json_object

FREE_MODELS = frozenset({"groq/llama-3.1-8b-instant", "groq/openai/gpt-oss-20b", "groq/openai/gpt-oss-120b"})
DEFAULT_FREE_MODEL = "groq/openai/gpt-oss-20b"
_FREE_OPENROUTER_MODEL = re.compile(r"openrouter/[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*:free")
_MAX_CATALOG_BYTES = 8 * 1024 * 1024
_CATALOG_TIMEOUT_SECONDS = 5.0
_CATALOG_ERROR = "Budget EUR 0: rotta OpenRouter gratuita/ZDR non verificabile"


@dataclass(frozen=True)
class FreeOpenRouterRoute:
    model: str
    upstream: str
    provider_name: str
    gateway: str
    supported_parameters: frozenset[str]
    reasoning_required: bool = False

    def require_parameters(self, *names: str) -> None:
        if not self.supported_parameters.issuperset(names):
            raise RuntimeError(_CATALOG_ERROR)

    def metadata(self) -> dict:
        return {
            "model": self.model,
            "upstream": self.upstream,
            "provider_name": self.provider_name,
            "gateway": self.gateway,
            "max_cost_usd": "0",
            "reasoning_required": self.reasoning_required,
        }


def free_only() -> bool:
    policy = os.getenv("LLM_COST_POLICY", "free_only").strip().lower()
    if policy not in {"free_only", "standard", "commercial_bounded"}:
        raise RuntimeError("LLM_COST_POLICY non riconosciuta")
    return policy == "free_only"


def assert_model_allowed(model: str) -> None:
    policy = os.getenv("LLM_COST_POLICY", "free_only").strip().lower()
    if policy not in {"free_only", "standard", "commercial_bounded"}:
        raise RuntimeError("LLM_COST_POLICY non riconosciuta")
    if policy == "commercial_bounded":
        from src.core.commercial_ai_profile import (
            assert_spend_mode_allows_dispatch,
            load_commercial_openrouter_config,
        )

        assert_spend_mode_allows_dispatch(commercial=True)
        config = load_commercial_openrouter_config()
        if is_openrouter_free_model(model) or model != config.prefixed_model:
            raise RuntimeError("Profilo commerciale: modello non autorizzato o etichettato Free")
        return
    if policy == "standard":
        if os.getenv("APP_ENV", "").strip().lower() in {"production", "prod", "staging"}:
            raise RuntimeError("LLM_COST_POLICY=standard non autorizzato in produzione o staging")
        return
    if is_openrouter_free_model(model):
        return
    if model not in FREE_MODELS:
        raise RuntimeError("Budget EUR 0: modello non autorizzato dal profilo free_only")
    if os.getenv("GROQ_FREE_ACCOUNT_CONFIRMED", "").lower() != "true":
        raise RuntimeError("Verificare il piano FREE Groq e impostare GROQ_FREE_ACCOUNT_CONFIRMED=true")


def is_openrouter_free_model(model: str) -> bool:
    return bool(_FREE_OPENROUTER_MODEL.fullmatch(model))


def _catalog_data(client: httpx.Client, path: str, *, gateway: str = OPENROUTER_GATEWAY):
    deadline = time.monotonic() + _CATALOG_TIMEOUT_SECONDS
    with client.stream("GET", f"{gateway}{path}") as response:
        if response.status_code != 200:
            raise ValueError("Catalog request did not return a full response")
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("Unsupported catalog encoding")
        body = bytearray()
        for chunk in response.iter_raw():
            if time.monotonic() >= deadline or len(body) + len(chunk) > _MAX_CATALOG_BYTES:
                raise ValueError("Catalog response exceeds limits")
            body.extend(chunk)
    payload = json.loads(body, parse_float=Decimal, object_pairs_hook=unique_provider_json_object,
                         parse_constant=reject_provider_json_constant)
    return payload["data"]


def _catalog_rows(value) -> list[dict]:
    if type(value) is not list or any(type(row) is not dict for row in value):
        raise ValueError("Invalid catalog rows")
    return value


def _single_catalog_row(rows: list[dict]) -> dict:
    if len(rows) != 1:
        raise ValueError("Unverifiable catalog identity")
    return rows[0]


def _zero_prices(row: dict) -> None:
    pricing = row["pricing"]
    if type(pricing) is not dict or not {"prompt", "completion", "request"} <= pricing.keys():
        raise ValueError("Missing pricing")
    for value in pricing.values():
        if type(value) not in {str, int, Decimal}:
            raise ValueError("Invalid price")
        if type(value) is str and (len(value) > 96
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value)):
            raise ValueError("Invalid price string")
        price = Decimal(value)
        if not price.is_finite() or not price.is_zero() or price.is_signed():
            raise ValueError("Unverified zero price")


def _catalog_strings(row: dict, key: str) -> frozenset[str]:
    names = row[key]
    if type(names) is not list or any(type(name) is not str for name in names):
        raise ValueError("Invalid catalog string list")
    return frozenset(names)


def _matches_pin(row: dict, upstream: str) -> bool:
    tag = row["tag"]
    if type(tag) is not str or not tag:
        raise ValueError("Invalid endpoint tag")
    # OpenRouter provider prefixes can also select variants. An authorization
    # for one endpoint requires the pin to select exactly one catalog row.
    return tag == upstream or tag.startswith(f"{upstream}/")


def assert_openrouter_catalog_free(model: str, api_key: str, upstream: str) -> FreeOpenRouterRoute:
    """Authorize one exact, currently cataloged Free route with strict ZDR."""
    if not is_openrouter_free_model(model):
        raise RuntimeError("Budget EUR 0: modello OpenRouter non valido")
    upstream = validate_openrouter_upstream(upstream)
    slug = model.removeprefix("openrouter/")
    try:
        with httpx.Client(
            verify=True, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(_CATALOG_TIMEOUT_SECONDS, connect=3.0),
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json",
                     "Accept-Encoding": "identity", "Cache-Control": "no-cache"},
        ) as client:
            # Use the same key's model catalog, including workspace and
            # guardrail filters. Strict ZDR is checked at endpoint level below.
            models = _catalog_rows(_catalog_data(client, "/models/user"))
            entry = _single_catalog_row([row for row in models if row.get("id") == slug])
            if (entry.get("canonical_slug", slug) != slug
                    or "/api/v1/chat/completions" not in _catalog_strings(entry, "endpoints")
                    or "text" not in _catalog_strings(entry["architecture"], "input_modalities")
                    or "text" not in _catalog_strings(entry["architecture"], "output_modalities")):
                raise ValueError("Model is not an exact text chat SKU")
            _zero_prices(entry)
            endpoint_index = _catalog_data(client, f"/models/{slug}/endpoints")
            if endpoint_index["id"] != slug:
                raise ValueError("Endpoint catalog names another model")
            endpoints = _catalog_rows(endpoint_index["endpoints"])
            endpoint = _single_catalog_row([row for row in endpoints if _matches_pin(row, upstream)])
            registry = _catalog_rows(_catalog_data(client, "/endpoints/zdr"))
            zdr_endpoint = _single_catalog_row([
                row for row in registry
                if row.get("model_id") == slug and _matches_pin(row, upstream)
            ])
            for row in (endpoint, zdr_endpoint):
                if (row["tag"] != upstream or row.get("model_id") != slug
                        or type(row.get("status")) is not int or row["status"] != 0):
                    raise ValueError("Endpoint is not an exact available pin")
                _zero_prices(row)
            if (zdr_endpoint.get("safety_retention") is not False
                    or endpoint.get("safety_retention", False) is not False):
                raise ValueError("Strict ZDR is not established")
            provider_name = endpoint["provider_name"]
            if (type(provider_name) is not str or not provider_name.strip()
                    or not re.fullmatch(r"[ -~]{1,128}", provider_name)
                    or provider_name != zdr_endpoint["provider_name"]):
                raise ValueError("Provider identity is inconsistent")
            supported_parameters = (
                _catalog_strings(endpoint, "supported_parameters")
                & _catalog_strings(zdr_endpoint, "supported_parameters")
            )
            reasoning = entry.get("reasoning")
            if reasoning is not None and type(reasoning) is not dict:
                raise ValueError("Invalid model reasoning description")
            reasoning = reasoning or {}
            for setting in ("mandatory", "default_enabled"):
                if setting in reasoning and type(reasoning[setting]) is not bool:
                    raise ValueError("Invalid model reasoning setting")
            reasoning_required = reasoning.get("mandatory", False) or reasoning.get("default_enabled", False)
            route = FreeOpenRouterRoute(
                slug, upstream, provider_name, OPENROUTER_GATEWAY, supported_parameters, reasoning_required,
            )
            route.require_parameters("temperature", "max_tokens")
            return route
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, InvalidOperation, RecursionError):
        raise RuntimeError(_CATALOG_ERROR) from None
