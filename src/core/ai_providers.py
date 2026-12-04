"""Provider adapters for the common CrewAI/LiteLLM chat interface.

Adapters only construct clients. Cost authorization is enforced separately,
before a provider key or endpoint is used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

OPENROUTER_GATEWAY = "https://openrouter.ai/api/v1"


def validate_openrouter_upstream(value: str) -> str:
    """Accept one provider or endpoint slug from reviewed server configuration."""
    upstream = value.strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*(?:/[a-z0-9][a-z0-9-]*)?", upstream):
        raise RuntimeError("OPENROUTER_APPROVED_UPSTREAM deve indicare un solo upstream approvato")
    return upstream


@dataclass(frozen=True)
class ProviderAdapter:
    name: str
    key_env: str
    model_prefix: str = ""
    base_url: str | None = None
    requires_base_url: bool = False
    deny_training: bool = False

    def client_params(
        self, model: str, api_key: str, base_url: str | None, *,
        approved_upstream: str | None = None, zero_cost: bool = False,
    ) -> dict[str, object]:
        params: dict[str, object] = {
            "model": model,
            "api_key": api_key,
        }
        if self.model_prefix and not model.startswith(self.model_prefix):
            params["model"] = f"{self.model_prefix}{model}"
        endpoint = base_url or self.base_url
        if self.requires_base_url and not endpoint:
            raise RuntimeError("AI_BASE_URL richiesta per AI_PROVIDER=openai_compatible")
        if base_url and self.name != "openai_compatible":
            raise RuntimeError(f"AI_BASE_URL non supportata da AI_PROVIDER={self.name}")
        if endpoint:
            try:
                parsed = urlparse(endpoint)
                hostname = parsed.hostname
            except ValueError as exc:
                raise RuntimeError("AI_BASE_URL non valida") from exc
            if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.username or parsed.password:
                raise RuntimeError("AI_BASE_URL non valida")
            if parsed.scheme == "http" and hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise RuntimeError("AI_BASE_URL remota deve usare HTTPS")
            params["base_url"] = endpoint
        if self.deny_training:
            provider_options = {
                "data_collection": "deny",
                "zdr": True,
                "allow_fallbacks": False,
            }
            if approved_upstream is not None:
                provider_options["only"] = [validate_openrouter_upstream(approved_upstream)]
            if zero_cost:
                if approved_upstream is None:
                    raise RuntimeError("Budget EUR 0: upstream OpenRouter non verificabile")
                provider_options["require_parameters"] = True
                provider_options["max_price"] = {"prompt": 0, "completion": 0, "request": 0, "image": 0}
            params["additional_params"] = {
                "extra_body": {"provider": provider_options},
            }
        return params


PROVIDERS: dict[str, ProviderAdapter] = {
    "groq": ProviderAdapter("groq", "GROQ_API_KEY", "groq/"),
    "openrouter": ProviderAdapter(
        "openrouter", "OPENROUTER_API_KEY", "openrouter/",
        OPENROUTER_GATEWAY, deny_training=True,
    ),
    "openai_compatible": ProviderAdapter(
        "openai_compatible", "AI_API_KEY", "openai/", requires_base_url=True,
    ),
    "cerebras": ProviderAdapter("cerebras", "CEREBRAS_API_KEY", "cerebras/"),
    "mistral": ProviderAdapter("mistral", "MISTRAL_API_KEY", "mistral/"),
}


def provider_for_model(model: str, configured: str = "") -> ProviderAdapter:
    """Honor an explicit provider, preserving legacy model-prefix inference."""
    if configured:
        adapter = PROVIDERS.get(configured)
        if adapter is None:
            raise RuntimeError(f"AI_PROVIDER non supportato: {configured}")
        for prefix in ("openrouter/", "groq/", "cerebras/", "mistral/"):
            if model.startswith(prefix) and prefix[:-1] != configured:
                raise RuntimeError("AI_PROVIDER non corrisponde al prefisso di AI_MODEL")
        return adapter
    for prefix in ("openrouter/", "groq/", "cerebras/", "mistral/"):
        if model.startswith(prefix):
            return PROVIDERS[prefix[:-1]]
    # Historical unprefixed OpenRouter model IDs remain supported.
    return PROVIDERS["openrouter"]
