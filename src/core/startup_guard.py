"""Fail-fast launch-profile checks for production startup (B1/B4)."""

from __future__ import annotations

import os
from urllib.parse import urlparse

from src.core.cost_policy import FREE_MODELS, is_openrouter_free_model


COMMERCIAL_BOOTSTRAP_PROFILE = "commercial_bootstrap"
SANDBOX_PROFILE = "sandbox"
STRIPE_MONTHLY_PRICE_ENV_NAMES = (
    "STRIPE_PRICE_STARTER",
    "STRIPE_PRICE_PRO",
    "STRIPE_PRICE_BUSINESS",
)
STRIPE_YEARLY_PRICE_ENV_NAMES = (
    "STRIPE_PRICE_STARTER_YEARLY",
    "STRIPE_PRICE_PRO_YEARLY",
    "STRIPE_PRICE_BUSINESS_YEARLY",
)
STRIPE_PRICE_ENV_NAMES = STRIPE_MONTHLY_PRICE_ENV_NAMES + STRIPE_YEARLY_PRICE_ENV_NAMES
MODEL_ENV_NAMES = (
    "AI_MODEL",
    "AI_MODEL_CHEAP",
    "AI_MODEL_PREMIUM",
    "AI_MODEL_FALLBACKS",
    "AI_MODEL_INTENT",
    "OPENROUTER_MODEL",
    "OPENROUTER_MODEL_CHEAP",
    "OPENROUTER_MODEL_PREMIUM",
    "OPENROUTER_MODEL_FALLBACKS",
    "OPENROUTER_MODEL_INTENT",
)
_PLACEHOLDER_MARKERS = (
    "<",
    ">",
    "xxx",
    "placeholder",
    "your-",
    "your_",
    "changeme",
    "change-me",
    "replace-me",
    "example",
    "dummy",
    "_here",
    "user:pass@",
    "username:password@",
)


def _is_placeholder(value: str) -> bool:
    normalized = value.strip().lower()
    return not normalized or any(
        marker in normalized for marker in _PLACEHOLDER_MARKERS
    )


def _require_safe_value(
    name: str, *, prefix: str | None = None, min_length: int = 1
) -> str:
    value = os.getenv(name, "").strip()
    if _is_placeholder(value):
        raise RuntimeError(f"AVVIO BLOCCATO: {name} mancante o placeholder")
    if prefix is not None and not value.startswith(prefix):
        raise RuntimeError(f"AVVIO BLOCCATO: {name} deve iniziare con {prefix}")
    if len(value) < min_length:
        raise RuntimeError(f"AVVIO BLOCCATO: {name} ha un formato non valido")
    return value


def _assert_free_groq_profile() -> None:
    policy = os.getenv("LLM_COST_POLICY", "").strip().lower()
    if policy == "commercial_bounded":
        from src.core.commercial_ai_profile import load_commercial_openrouter_config, spend_mode
        from src.core.provider_evidence import parse_stored_provider_usd

        if spend_mode() == "bounded":
            from src.core.ai_reliability.flags import _env_bool
            for flag in ("MELPIS_AI_REL_RUNTIME_V2", "MELPIS_AI_REL_GUARDRAILS_V2", "MELPIS_AI_REL_STRIP_EXTRACT_ENV"):
                if not _env_bool(flag):
                    raise RuntimeError(f"AVVIO BLOCCATO: {flag} richiesto per il profilo commerciale")
        if spend_mode() not in {"bounded", "stop"}:
            raise RuntimeError("AVVIO BLOCCATO: commercial_bounded richiede MELPIS_AI_SPEND_MODE=bounded o stop")
        provider = os.getenv("AI_PROVIDER", "openrouter").strip().lower()
        if provider != "openrouter":
            raise RuntimeError("AVVIO BLOCCATO: commercial_bounded richiede AI_PROVIDER=openrouter")
        _require_safe_value("OPENROUTER_API_KEY", min_length=16)
        cfg = load_commercial_openrouter_config()
        try:
            global_cap = parse_stored_provider_usd(_require_safe_value("MELPIS_AI_GLOBAL_USD"))
            if global_cap <= 0:
                raise ValueError
        except ValueError as exc:
            raise RuntimeError("AVVIO BLOCCATO: MELPIS_AI_GLOBAL_USD non valido") from exc
        if os.getenv("AI_BASE_URL", "").strip() or os.getenv("AI_API_KEY", "").strip():
            raise RuntimeError("AVVIO BLOCCATO: endpoint/chiave AI custom non autorizzati nel profilo commerciale")
        if os.getenv("AI_MODEL_FALLBACKS", "").strip() or os.getenv("OPENROUTER_MODEL_FALLBACKS", "").strip():
            raise RuntimeError("AVVIO BLOCCATO: fallback modelli vietati nel profilo commerciale")
        for name in MODEL_ENV_NAMES:
            configured = os.getenv(name, "").strip()
            if not configured:
                continue
            models = [m.strip() for m in configured.split(",") if m.strip()]
            if any(is_openrouter_free_model(m) or m != cfg.prefixed_model for m in models):
                raise RuntimeError(f"AVVIO BLOCCATO: {name} contiene un modello fuori allowlist commerciale")
        return

    if policy != "free_only":
        raise RuntimeError("AVVIO BLOCCATO: LLM_COST_POLICY deve essere free_only o commercial_bounded")
    provider = os.getenv("AI_PROVIDER", "groq").strip().lower()
    if provider not in {"groq", "openrouter"}:
        raise RuntimeError("AVVIO BLOCCATO: provider non autorizzato nel profilo EUR 0")
    if provider == "groq" and os.getenv("GROQ_FREE_ACCOUNT_CONFIRMED", "").strip().lower() != "true":
        raise RuntimeError("AVVIO BLOCCATO: account Groq FREE non confermato")
    if provider == "groq" and os.getenv("GROQ_ZDR_CONFIRMED", "").strip().lower() != "true":
        raise RuntimeError("AVVIO BLOCCATO: Groq ZDR non confermato")
    if provider == "groq":
        _require_safe_value("GROQ_API_KEY", prefix="gsk_", min_length=16)
    else:
        from src.core.ai_providers import validate_openrouter_upstream

        _require_safe_value("OPENROUTER_API_KEY", min_length=16)
        _require_safe_value("AI_MODEL", prefix="openrouter/")
        validate_openrouter_upstream(_require_safe_value("OPENROUTER_APPROVED_UPSTREAM"))
    if os.getenv("AI_BASE_URL", "").strip() or os.getenv("AI_API_KEY", "").strip():
        raise RuntimeError("AVVIO BLOCCATO: endpoint/chiave AI custom non autorizzati nel profilo EUR 0")

    for name in MODEL_ENV_NAMES:
        configured = os.getenv(name, "")
        models = (model.strip() for model in configured.split(","))
        allowed = (lambda model: model in FREE_MODELS) if provider == "groq" else is_openrouter_free_model
        if any(not allowed(model) for model in models if model):
            raise RuntimeError(
                f"AVVIO BLOCCATO: {name} contiene un modello fuori allowlist"
            )


def _assert_stripe_profile(profile: str) -> None:
    sandbox_only = os.getenv("SANDBOX_ONLY", "").strip().lower()
    if profile == COMMERCIAL_BOOTSTRAP_PROFILE:
        if sandbox_only != "false":
            raise RuntimeError(
                "AVVIO BLOCCATO: commercial_bootstrap richiede SANDBOX_ONLY=false"
            )
        _require_safe_value("STRIPE_SECRET_KEY", prefix="sk_live_", min_length=16)
        _require_safe_value("STRIPE_PUBLISHABLE_KEY", prefix="pk_live_", min_length=16)
        _require_safe_value("STRIPE_WEBHOOK_SECRET", prefix="whsec_", min_length=16)
        for name in STRIPE_MONTHLY_PRICE_ENV_NAMES:
            _require_safe_value(name, prefix="price_", min_length=12)
        annual_enabled = os.getenv("STRIPE_ANNUAL_PRICING_ENABLED", "").strip().lower()
        if annual_enabled != "false":
            raise RuntimeError(
                "AVVIO BLOCCATO: STRIPE_ANNUAL_PRICING_ENABLED deve essere false in commercial_bootstrap"
            )
        return

    if sandbox_only != "true":
        raise RuntimeError("AVVIO BLOCCATO: sandbox richiede SANDBOX_ONLY=true")
    _require_safe_value("STRIPE_SECRET_KEY", prefix="sk_test_", min_length=16)
    _require_safe_value("STRIPE_PUBLISHABLE_KEY", prefix="pk_test_", min_length=16)
    _require_safe_value("STRIPE_WEBHOOK_SECRET", prefix="whsec_", min_length=16)


def assert_production_safe() -> None:
    from src.core.security.docs import is_production

    stripe_secret = os.getenv("STRIPE_SECRET_KEY", "").strip()
    stripe_publishable = os.getenv("STRIPE_PUBLISHABLE_KEY", "").strip()
    if not is_production():
        if stripe_secret.startswith("sk_live_") or stripe_publishable.startswith(
            "pk_live_"
        ):
            raise RuntimeError(
                "AVVIO BLOCCATO: credenziali Stripe live non autorizzate fuori produzione."
            )
        return

    if os.getenv("AUTH_COOKIE_SECURE", "true").strip().lower() not in {
        "1",
        "true",
        "yes",
    }:
        raise RuntimeError(
            "AVVIO BLOCCATO: AUTH_COOKIE_SECURE deve essere true in produzione"
        )
    public_app_url = urlparse(os.getenv("PUBLIC_APP_URL", "").strip())
    if public_app_url.scheme != "https" or not public_app_url.netloc:
        raise RuntimeError(
            "AVVIO BLOCCATO: PUBLIC_APP_URL deve usare HTTPS in produzione"
        )

    demo = os.getenv("DEMO_MODE", "").strip().lower() in ("1", "true", "yes")
    if demo:
        raise RuntimeError(
            "AVVIO BLOCCATO: DEMO_MODE attivo con APP_ENV=production (B1). "
            "Rimuovi DEMO_MODE dalla configurazione di produzione."
        )

    profile = os.getenv("LAUNCH_PROFILE", "").strip().lower()
    if profile not in {COMMERCIAL_BOOTSTRAP_PROFILE, SANDBOX_PROFILE}:
        raise RuntimeError(
            "AVVIO BLOCCATO: LAUNCH_PROFILE deve essere commercial_bootstrap o sandbox"
        )

    _assert_free_groq_profile()
    _assert_stripe_profile(profile)

    if os.getenv("GOOGLE_BUSINESS_ENABLED", "false").strip().lower() != "false":
        raise RuntimeError("AVVIO BLOCCATO: GOOGLE_BUSINESS_ENABLED deve restare false al lancio")

    from src.core.calendar.production_readiness import calendar_production_readiness_errors

    calendar_findings = calendar_production_readiness_errors(os.environ)
    if calendar_findings:
        raise RuntimeError("AVVIO BLOCCATO: " + "; ".join(calendar_findings))

    key = os.getenv("ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "AVVIO BLOCCATO: ENCRYPTION_KEY mancante in produzione (B4). "
            'Genera con: python -c "from cryptography.fernet import Fernet; '
            'print(Fernet.generate_key().decode())"'
        )
    from cryptography.fernet import Fernet

    try:
        Fernet(key)
    except Exception as exc:
        raise RuntimeError(
            "AVVIO BLOCCATO: ENCRYPTION_KEY non e' una chiave Fernet valida (B4)."
        ) from exc

    from src.core.release_config import network_config_errors

    findings = network_config_errors(os.environ)
    if findings:
        raise RuntimeError("AVVIO BLOCCATO: " + "; ".join(findings))
