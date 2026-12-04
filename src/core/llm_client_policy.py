"""Shared, server-only policy for constructing generation clients."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from src.core.ai_providers import ProviderAdapter, provider_for_model, validate_openrouter_upstream
from src.core.cost_policy import (
    FreeOpenRouterRoute,
    assert_model_allowed,
    assert_openrouter_catalog_free,
    free_only,
)


def configured_openrouter_upstream(*, required: bool = False) -> str | None:
    """Validate the upstream locally before a client or health check is created."""
    configured = os.getenv("OPENROUTER_APPROVED_UPSTREAM", "")
    deployed = os.getenv("APP_ENV", "").strip().lower() in {"production", "prod", "staging"}
    if configured.strip() or deployed or required:
        return validate_openrouter_upstream(configured)
    return None


@dataclass(frozen=True)
class LLMClientPolicy:
    """Validated inputs needed to construct one provider client.

    Instances are server-side configuration objects. Secret-bearing fields are
    excluded from repr output so accidental diagnostic logging cannot expose
    keys or custom endpoints.
    """

    provider: ProviderAdapter
    model: str
    api_key: str = field(repr=False)
    base_url: str | None = field(repr=False)
    approved_upstream: str | None = None
    free_route: FreeOpenRouterRoute | None = None

    @property
    def requires_openrouter_free_route(self) -> bool:
        return self.provider.name == "openrouter" and (
            free_only() or self.model.endswith(":free") or self.free_route is not None
        )

    def verify_free_dispatch(self) -> FreeOpenRouterRoute | None:
        """Check the exact route before every POST, including reused CrewAI clients."""
        if not self.requires_openrouter_free_route:
            return None
        if not self.approved_upstream:
            raise RuntimeError("Budget EUR 0: upstream OpenRouter non verificabile")
        route = assert_openrouter_catalog_free(self.model, self.api_key, self.approved_upstream)
        if self.free_route is not None and route != self.free_route:
            raise RuntimeError("Budget EUR 0: configurazione della rotta OpenRouter cambiata")
        return route

    def client_params(self) -> dict[str, object]:
        """Return the provider's constructor arguments, including its secret key."""
        return self.provider.client_params(
            self.model, self.api_key, self.base_url, approved_upstream=self.approved_upstream,
            zero_cost=self.requires_openrouter_free_route,
        )


def resolve_llm_client_policy(model: str) -> LLMClientPolicy:
    """Validate and resolve existing environment-backed generation policy."""
    assert_model_allowed(model)

    configured_provider = os.getenv("AI_PROVIDER", "").strip().lower()
    provider = provider_for_model(model, configured_provider)
    free_profile = free_only()
    openrouter_free = provider.name == "openrouter" and (free_profile or model.endswith(":free"))
    base_url = os.getenv("AI_BASE_URL", "").strip() or None

    if free_profile and (provider.name not in {"groq", "openrouter"} or base_url):
        raise RuntimeError("Budget EUR 0: provider o endpoint non autorizzato")

    key_env = provider.key_env
    if provider.name == "openai_compatible" or (configured_provider and not free_profile and not openrouter_free):
        key_env = "AI_API_KEY" if os.getenv("AI_API_KEY", "").strip() else provider.key_env
    api_key = os.getenv(key_env, "").strip()
    if not api_key:
        raise RuntimeError(
            f"{key_env} non trovata. Copia .env.example in .env e inserisci "
            f"la chiave API per il provider '{provider.name}'."
        )

    approved_upstream = None
    if provider.name == "openrouter":
        approved_upstream = configured_openrouter_upstream(required=openrouter_free)

    # Validate endpoint rules here, before returning a policy that could be
    # mistaken for permission to construct a client.
    policy = LLMClientPolicy(
        provider=provider, model=model, api_key=api_key, base_url=base_url,
        approved_upstream=approved_upstream,
    )
    policy.client_params()
    return policy
