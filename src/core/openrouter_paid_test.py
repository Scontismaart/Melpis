"""Server-only contract for one isolated OpenRouter EU accounting rehearsal."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from uuid import UUID

import httpx

from src.core.cost_policy import (
    _CATALOG_TIMEOUT_SECONDS,
    _catalog_data,
    _catalog_rows,
    _catalog_strings,
    _matches_pin,
    _single_catalog_row,
)

MODEL = "openai/gpt-oss-120b"
UPSTREAM = "amazon-bedrock/eu-west-1"
GATEWAY = "https://eu.openrouter.ai/api/v1"
MAX_PROMPT_TOKENS = 10_000
MAX_COMPLETION_TOKENS = 1000
MAX_COST_USD = Decimal("0.01")
PROMPT_PRICE_USD = Decimal("0.00000018")
COMPLETION_PRICE_USD = Decimal("0.00000070")


@dataclass(frozen=True)
class OpenRouterPaidTest:
    """Unserialised runtime input supplied only by the isolated test composition."""

    organization_id: UUID
    owner_auth_user_id: UUID
    run_id: UUID
    workspace_id: str
    api_key: str = field(repr=False)

    def __post_init__(self):
        self.assert_test_process()
        if (any(type(value) is not UUID or not value.int for value in (
                self.organization_id, self.owner_auth_user_id, self.run_id,
            ))
                or type(self.workspace_id) is not str
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{2,127}", self.workspace_id)
                or type(self.api_key) is not str
                or not re.fullmatch(r"[!-~]{16,256}", self.api_key)):
            raise RuntimeError("Invalid paid Test scope")

    @staticmethod
    def assert_test_process() -> None:
        if (os.getenv("APP_ENV") != "test" or os.getenv("SANDBOX_ONLY") != "true"):
            raise RuntimeError("Paid OpenRouter scope requires the isolated Test process")

    def permits(self, organization_id, auth_user_id, *, simulator: bool) -> bool:
        self.assert_test_process()
        return (simulator is True and organization_id == self.organization_id
                and auth_user_id == self.owner_auth_user_id)


@dataclass(frozen=True)
class PaidOpenRouterRoute:
    provider_name: str
    max_prompt_tokens: int
    max_completion_tokens: int
    supported_parameters: frozenset[str]
    model: str = field(default=MODEL, init=False)
    upstream: str = field(default=UPSTREAM, init=False)
    gateway: str = field(default=GATEWAY, init=False)
    reasoning_required: bool = field(default=True, init=False)

    def metadata(self) -> dict:
        reserve = (
            self.max_prompt_tokens * PROMPT_PRICE_USD
            + self.max_completion_tokens * COMPLETION_PRICE_USD
        )
        return {
            "model": MODEL, "upstream": UPSTREAM, "provider_name": self.provider_name,
            "gateway": GATEWAY, "max_cost_usd": format(MAX_COST_USD, "f"),
            "reserved_cost_usd": format(reserve, "f"),
            "prompt_price_usd": format(PROMPT_PRICE_USD, "f"),
            "completion_price_usd": format(COMPLETION_PRICE_USD, "f"),
            "max_prompt_tokens": self.max_prompt_tokens,
            "max_completion_tokens": self.max_completion_tokens, "reasoning_required": True,
        }

    def require_parameters(self, *names: str) -> None:
        if not self.supported_parameters.issuperset(names):
            raise RuntimeError("Paid Test endpoint does not support the application parameters")


def paid_provider_options() -> dict:
    return {
        "only": [UPSTREAM], "data_collection": "deny", "zdr": True,
        "allow_fallbacks": False, "require_parameters": True,
        "max_price": {"prompt": 0.18, "completion": 0.70, "request": 0, "image": 0},
    }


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


def _verify_prices(row: dict, *, pin_exact: bool) -> None:
    raw = row["pricing"]
    if type(raw) is not dict or not {"prompt", "completion", "request"} <= raw.keys():
        raise ValueError("Missing pricing")
    prices = {key: _catalog_price(value) for key, value in raw.items()}
    if any(value != 0 for key, value in prices.items() if key not in {"prompt", "completion"}):
        raise ValueError("Paid Test extras are not authorized")
    if pin_exact and (prices["prompt"], prices["completion"]) != (
        PROMPT_PRICE_USD, COMPLETION_PRICE_USD,
    ):
        raise ValueError("Pinned endpoint prices changed")


def _certified_dispatch_input_bound(_messages: list[dict[str, str]], _max_tokens: int) -> int:
    # Require evidence for the authenticated route's complete input rendering,
    # enforced output cap (including reasoning), and billable price dimensions.
    # A local tokenizer estimate cannot establish the gateway's limits. Only
    # the isolated offline rehearsal replaces this with synthetic evidence.
    raise RuntimeError("Paid Test token and cost limits are not certified for this upstream")


def verify_paid_dispatch(
    scope: OpenRouterPaidTest, messages: list[dict[str, str]], max_tokens: int,
) -> PaidOpenRouterRoute:
    if type(scope) is not OpenRouterPaidTest:
        raise RuntimeError("Invalid paid Test scope")
    scope.assert_test_process()
    bound = _certified_dispatch_input_bound(messages, max_tokens)
    if (type(bound) is not int or not 1 <= bound <= MAX_PROMPT_TOKENS
            or type(max_tokens) is not int or not 1 <= max_tokens <= MAX_COMPLETION_TOKENS
            or bound * PROMPT_PRICE_USD + max_tokens * COMPLETION_PRICE_USD > MAX_COST_USD):
        raise RuntimeError("Paid Test request exceeds the authorized token or spend limit")
    try:
        with httpx.Client(
            verify=True, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(_CATALOG_TIMEOUT_SECONDS, connect=3.0),
            headers={"Authorization": f"Bearer {scope.api_key}", "Accept": "application/json",
                     "Accept-Encoding": "identity", "Cache-Control": "no-cache"},
        ) as client:
            models = _catalog_rows(_catalog_data(client, "/models/user", gateway=GATEWAY))
            entry = _single_catalog_row([row for row in models if row.get("id") == MODEL])
            if (entry.get("canonical_slug", MODEL) != MODEL
                    or "/api/v1/chat/completions" not in _catalog_strings(entry, "endpoints")
                    or "text" not in _catalog_strings(entry["architecture"], "input_modalities")
                    or "text" not in _catalog_strings(entry["architecture"], "output_modalities")):
                raise ValueError("Paid Test model is not the authorized text chat SKU")
            _verify_prices(entry, pin_exact=False)
            endpoints = _catalog_data(client, f"/models/{MODEL}/endpoints", gateway=GATEWAY)
            if endpoints["id"] != MODEL:
                raise ValueError("Endpoint catalog names another model")
            endpoint = _single_catalog_row([
                row for row in _catalog_rows(endpoints["endpoints"]) if _matches_pin(row, UPSTREAM)
            ])
            registry = _catalog_rows(_catalog_data(client, "/endpoints/zdr", gateway=GATEWAY))
            zdr_endpoint = _single_catalog_row([
                row for row in registry if row.get("model_id") == MODEL and _matches_pin(row, UPSTREAM)
            ])
        for row in (endpoint, zdr_endpoint):
            if (row["tag"] != UPSTREAM or row.get("model_id") != MODEL
                    or type(row.get("status")) is not int or row["status"] != 0):
                raise ValueError("Endpoint is not the authorized exact pin")
            _verify_prices(row, pin_exact=True)
        provider_name = endpoint.get("provider_name")
        if (type(provider_name) is not str or not re.fullmatch(r"[ -~]{1,128}", provider_name)
                or not provider_name.strip() or provider_name != zdr_endpoint.get("provider_name")
                or zdr_endpoint.get("safety_retention") is not False
                or endpoint.get("safety_retention", False) is not False):
            raise ValueError("Strict ZDR and provider identity are not established")
        supported = (
            _catalog_strings(endpoint, "supported_parameters")
            & _catalog_strings(zdr_endpoint, "supported_parameters")
        )
        route = PaidOpenRouterRoute(provider_name, bound, max_tokens, supported)
        route.require_parameters("temperature", "max_tokens")
        return route
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, InvalidOperation, RecursionError):
        raise RuntimeError("The exact paid OpenRouter EU Test endpoint could not be verified") from None
