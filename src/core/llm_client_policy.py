"""Shared, server-only policy for constructing generation clients."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from src.core.ai_providers import PROVIDERS, ProviderAdapter, provider_for_model, validate_openrouter_upstream
from src.core.commercial_ai_profile import (
    CommercialOpenRouterConfig,
    CommercialOpenRouterRoute,
    commercial_profile_enabled,
    load_commercial_openrouter_config,
    verify_commercial_dispatch,
)
from src.core.cost_policy import (
    FreeOpenRouterRoute,
    assert_model_allowed,
    assert_openrouter_catalog_free,
    free_only,
)
from src.core.openrouter_paid_test import (
    GATEWAY as PAID_TEST_GATEWAY,
    MODEL as PAID_TEST_MODEL,
    UPSTREAM as PAID_TEST_UPSTREAM,
    OpenRouterPaidTest,
    paid_provider_options,
    verify_paid_dispatch,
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
    paid_test: OpenRouterPaidTest | None = field(default=None, repr=False)
    commercial_config: CommercialOpenRouterConfig | None = field(default=None, repr=False)

    @property
    def requires_openrouter_free_route(self) -> bool:
        return (self.paid_test is None and self.commercial_config is None
                and self.provider.name == "openrouter"
                and (free_only() or self.model.endswith(":free") or self.free_route is not None))

    @property
    def requires_commercial_route(self) -> bool:
        return self.paid_test is None and self.commercial_config is not None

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

    def verify_commercial_dispatch(self, messages, max_tokens, *, tools=None) -> CommercialOpenRouterRoute:
        if self.commercial_config is None:
            raise RuntimeError("Commercial OpenRouter configuration missing")
        return verify_commercial_dispatch(
            self.commercial_config, self.api_key, messages, max_tokens, tools=tools,
        )

    def client_params(self) -> dict[str, object]:
        """Return the provider's constructor arguments, including its secret key."""
        if self.paid_test is not None:
            if (type(self.paid_test) is not OpenRouterPaidTest
                    or self.commercial_config is not None
                    or self.provider is not PROVIDERS["openrouter"]
                    or self.model != f"openrouter/{PAID_TEST_MODEL}"
                    or self.api_key != self.paid_test.api_key
                    or self.base_url != PAID_TEST_GATEWAY
                    or self.approved_upstream != PAID_TEST_UPSTREAM
                    or self.free_route is not None):
                raise RuntimeError("Invalid paid Test client policy")
            self.paid_test.assert_test_process()
            return {"model": self.model, "api_key": self.api_key, "base_url": PAID_TEST_GATEWAY,
                    "additional_params": {"extra_body": {"provider": paid_provider_options()}}}
        if self.commercial_config is not None:
            cfg = self.commercial_config
            if (type(cfg) is not CommercialOpenRouterConfig
                    or self.provider is not PROVIDERS["openrouter"]
                    or self.model != cfg.prefixed_model
                    or self.base_url != cfg.gateway
                    or self.approved_upstream != cfg.upstream
                    or self.free_route is not None):
                raise RuntimeError("Invalid commercial OpenRouter client policy")
            return {
                "model": self.model,
                "api_key": self.api_key,
                "base_url": cfg.gateway,
                "additional_params": {"extra_body": {"provider": cfg.provider_options()}},
            }
        return self.provider.client_params(
            self.model, self.api_key, self.base_url, approved_upstream=self.approved_upstream,
            zero_cost=self.requires_openrouter_free_route,
        )

    def verify_paid_dispatch(self, messages, max_tokens):
        return verify_paid_dispatch(self.paid_test, messages, max_tokens)


def resolve_llm_client_policy(model: str, *, paid_test: OpenRouterPaidTest | None = None) -> LLMClientPolicy:
    """Validate and resolve existing environment-backed generation policy."""
    if paid_test is not None:
        if type(paid_test) is not OpenRouterPaidTest or model != f"openrouter/{PAID_TEST_MODEL}":
            raise RuntimeError("Model is not authorized by the paid Test scope")
        policy = LLMClientPolicy(
            provider=PROVIDERS["openrouter"], model=model, api_key=paid_test.api_key,
            base_url=PAID_TEST_GATEWAY, approved_upstream=PAID_TEST_UPSTREAM, paid_test=paid_test,
        )
        policy.client_params()
        return policy
    assert_model_allowed(model)
    if commercial_profile_enabled():
        configured_provider = os.getenv("AI_PROVIDER", "openrouter").strip().lower()
        if configured_provider != "openrouter":
            raise RuntimeError("Profilo commerciale richiede AI_PROVIDER=openrouter")
        if os.getenv("AI_BASE_URL", "").strip():
            raise RuntimeError("AI_BASE_URL non autorizzata nel profilo commerciale")
        cfg = load_commercial_openrouter_config()
        if model != cfg.prefixed_model:
            raise RuntimeError("Modello fuori allowlist commerciale")
        api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
        if len(api_key) < 16:
            raise RuntimeError("OPENROUTER_API_KEY mancante o non valida per il profilo commerciale")
        policy = LLMClientPolicy(
            provider=PROVIDERS["openrouter"],
            model=cfg.prefixed_model,
            api_key=api_key,
            base_url=cfg.gateway,
            approved_upstream=cfg.upstream,
            commercial_config=cfg,
        )
        policy.client_params()
        return policy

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
