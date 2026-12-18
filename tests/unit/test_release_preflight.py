import base64
import importlib.util
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from dotenv import dotenv_values


_SPEC = importlib.util.spec_from_file_location(
    "release_preflight", Path("scripts/release_preflight.py")
)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
validate = _MODULE.validate
STRIPE_PRICE_ENV_NAMES = _MODULE.STRIPE_PRICE_ENV_NAMES
IMAGE_REFERENCE_ENV_NAMES = _MODULE.IMAGE_REFERENCE_ENV_NAMES
LEGAL_IDENTITY_ENV_NAMES = _MODULE.LEGAL_IDENTITY_ENV_NAMES
LEGAL_REVIEW_APPROVAL_ENV_NAMES = _MODULE.LEGAL_REVIEW_APPROVAL_ENV_NAMES
LEGAL_DECISION_INTEGER_ENV_NAMES = _MODULE.LEGAL_DECISION_INTEGER_ENV_NAMES


def test_production_example_declares_safe_commercial_defaults():
    config = dotenv_values(".env.production.example")
    assert config["LAUNCH_PROFILE"] == "commercial_bootstrap"
    assert config["SANDBOX_ONLY"] == "false"
    assert config["GROQ_FREE_ACCOUNT_CONFIRMED"] == "false"
    assert config["GROQ_ZDR_CONFIRMED"] == "false"
    assert config["GOOGLE_CALENDAR_ENABLED"] == "false"
    assert config["GOOGLE_BUSINESS_ENABLED"] == "false"
    assert validate(config)


def test_general_example_is_an_explicit_disabled_sandbox():
    config = dotenv_values(".env.example")
    assert config["LAUNCH_PROFILE"] == "sandbox"
    assert config["SANDBOX_ONLY"] == "true"
    assert config["GOOGLE_CALENDAR_ENABLED"] == "false"
    assert config["GOOGLE_BUSINESS_ENABLED"] == "false"


def common_config():
    return {
        "APP_ENV": "production",
        "LLM_COST_POLICY": "free_only",
        "GROQ_FREE_ACCOUNT_CONFIRMED": "true",
        "GROQ_ZDR_CONFIRMED": "true",
        "AUTH_COOKIE_SECURE": "true",
        "RATE_LIMIT_BACKEND": "redis",
        "GOOGLE_CALENDAR_ENABLED": "false",
        "GOOGLE_BUSINESS_ENABLED": "false",
        "DATABASE_URL": "postgresql://u:p@db/x?sslmode=require",
        "SUPABASE_URL": "https://project.supabase.co",
        "SUPABASE_ANON_KEY": "anon-unit-safe-value",
        # Public synthetic fixture, never a deployment key. Random base64 can
        # contain placeholder markers (for example xxx), correctly rejected
        # by preflight and causing unrelated configuration tests to flake.
        "ENCRYPTION_KEY": base64.urlsafe_b64encode(bytes(range(32))).decode("ascii"),
        "PUBLIC_APP_URL": "https://melpis.it",
        "CORS_ORIGINS": "https://melpis.it,https://app.melpis.it",
        "META_APP_SECRET": "meta-unit-safe-value",
        "META_VERIFY_TOKEN": "verify-unit-safe-value",
        "GROQ_API_KEY": "gsk_unit_safe_value",
        "MELPIS_API_IMAGE_REF": "ghcr.io/melpis/api@sha256:" + "a" * 64,
        "MELPIS_WEB_IMAGE_REF": "ghcr.io/melpis/web@sha256:" + "b" * 64,
        "CADDY_SITE_MODE": "temporary",
        "PUBLIC_HOST": "temporary.melpis.test",
        "LEGAL_ENTITY_NAME": "Melpis S.r.l.",
        "LEGAL_ENTITY_REGISTERED_OFFICE": "Via Roma 1, Roma",
        "LEGAL_ENTITY_VAT_NUMBER": "IT12345678901",
        "LEGAL_PRIVACY_CONTACT_EMAIL": "privacy@melpis.invalid",
        "LEGAL_FORUM": "Roma",
        "LEGAL_DOCUMENT_EFFECTIVE_DATE": "2026-09-21",
        "LEGAL_PUBLIC_DOCUMENTS_REVIEWED": "true",
        "LEGAL_PRIVACY_REVIEW_APPROVED": "true",
        "LEGAL_TERMS_REVIEW_APPROVED": "true",
        "LEGAL_DPA_REVIEW_APPROVED": "true",
        "LEGAL_PAYMENT_SUSPENSION_DAYS": "14",
        "LEGAL_ACCOUNT_TERMINATION_DAYS": "30",
        "STRIPE_WEBHOOK_SECRET": "whsec_unit_safe_value",
        "TRUSTED_PROXY_CIDRS": "172.30.0.0/24",
        "OPENROUTER_MODEL": "groq/openai/gpt-oss-20b",
        "OPENROUTER_MODEL_CHEAP": "groq/llama-3.1-8b-instant",
        "OPENROUTER_MODEL_PREMIUM": "groq/openai/gpt-oss-20b",
        "OPENROUTER_MODEL_FALLBACKS": (
            "groq/llama-3.1-8b-instant,groq/openai/gpt-oss-120b"
        ),
    }


def commercial_config():
    config = common_config()
    config.update(
        {
            "LAUNCH_PROFILE": "commercial_bootstrap",
            "SANDBOX_ONLY": "false",
            "STRIPE_ANNUAL_PRICING_ENABLED": "false",
            "STRIPE_SECRET_KEY": "sk_live_unit_safe_value",
            "STRIPE_PUBLISHABLE_KEY": "pk_live_unit_safe_value",
        }
    )
    config.update(
        {name: f"price_live_{name.lower()}" for name in STRIPE_PRICE_ENV_NAMES}
    )
    return config


def sandbox_config():
    config = common_config()
    config.update(
        {
            "LAUNCH_PROFILE": "sandbox",
            "SANDBOX_ONLY": "true",
            "STRIPE_SECRET_KEY": "sk_test_unit_safe_value",
            "STRIPE_PUBLISHABLE_KEY": "pk_test_unit_safe_value",
            "WHATSAPP_TEST_RECIPIENTS": "39000000000",
        }
    )
    return config


def test_valid_commercial_bootstrap_configuration_passes():
    assert validate(commercial_config()) == []


def test_valid_sandbox_configuration_passes():
    assert validate(sandbox_config()) == []


def test_valid_fernet_format_does_not_bypass_placeholder_rejection():
    config = sandbox_config()
    synthetic_key = "XXX" + "A" * 40 + "="
    Fernet(synthetic_key.encode("ascii"))
    config["ENCRYPTION_KEY"] = synthetic_key
    assert "ENCRYPTION_KEY: missing or placeholder" in validate(config)


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("DATABASE_URL", "postgresql://u:p@db/x?sslmode=disable#sslmode=require"),
        ("DATABASE_URL", "postgresql://u:sslmode=require@db/x?sslmode=disable"),
        ("DATABASE_URL", "postgresql://u:p@db/x?sslmode=require&sslmode=disable"),
        ("DATABASE_URL", "https://db/x?sslmode=require"),
        ("DATABASE_URL", "postgresql://u:p@db:notaport/x?sslmode=require"),
        ("DATABASE_URL", "postgresql://user:pass@db/x?sslmode=require"),
        ("SUPABASE_URL", "http://project.supabase.co"),
        ("SUPABASE_URL", "https://user:private@project.supabase.co"),
        ("SUPABASE_ANON_KEY", "changeme"),
        ("CORS_ORIGINS", "*"),
        ("CORS_ORIGINS", "http://melpis.it"),
        ("CORS_ORIGINS", "https://unapproved.invalid"),
        ("CORS_ORIGINS", "https://melpis.it/path"),
        ("CORS_ORIGINS", "https://user:private@melpis.it"),
        ("CORS_ORIGINS", ""),
        ("CSRF_TRUSTED_ORIGINS", "https://unapproved.invalid"),
        ("TRUSTED_PROXY_CIDRS", "::/0"),
        ("TRUSTED_PROXY_CIDRS", "0.0.0.0/1"),
        ("TRUSTED_PROXY_CIDRS", ""),
    ),
)
def test_network_config_fails_closed_in_preflight_and_runtime(monkeypatch, name, value):
    from src.core.startup_guard import assert_production_safe

    config = sandbox_config()
    config[name] = value
    assert any(name in finding for finding in validate(config))
    for key, item in config.items():
        monkeypatch.setenv(key, item)
    monkeypatch.delenv("DEMO_MODE", raising=False)
    with pytest.raises(RuntimeError, match=name):
        assert_production_safe()


@pytest.mark.parametrize("mode", ("require", "verify-ca", "verify-full"))
def test_network_config_accepts_effective_tls_modes(monkeypatch, mode):
    from src.core.startup_guard import assert_production_safe

    config = sandbox_config()
    config["DATABASE_URL"] = f"postgresql://u:p@db/x?sslmode={mode}"
    assert validate(config) == []
    for key, item in config.items():
        monkeypatch.setenv(key, item)
    monkeypatch.delenv("DEMO_MODE", raising=False)
    assert_production_safe()


def test_network_failures_never_echo_configuration_values():
    from src.core.release_config import network_config_errors

    config = sandbox_config()
    config.update({
        "DATABASE_URL": "postgresql://u:private-value@db/x?sslmode=disable",
        "SUPABASE_URL": "https://u:private-value@project.supabase.co",
        "CORS_ORIGINS": "https://u:private-value@melpis.it",
    })
    findings = network_config_errors(config)
    assert len(findings) == 3
    assert "private-value" not in " ".join(findings)


def test_temporary_public_host_requires_its_own_explicit_origin():
    from src.core.release_config import network_config_errors

    config = sandbox_config()
    config["PUBLIC_APP_URL"] = "https://beta.melpis.test"
    assert any("CORS_ORIGINS" in finding for finding in network_config_errors(config))
    config["CORS_ORIGINS"] = "https://beta.melpis.test"
    assert network_config_errors(config) == []


@pytest.mark.parametrize("name", LEGAL_IDENTITY_ENV_NAMES)
def test_production_preflight_blocks_unresolved_legal_identity_tokens(name):
    config = commercial_config()
    config[name] = "<replace-me>"
    assert f"{name}: missing or placeholder" in validate(config)


@pytest.mark.parametrize("name", LEGAL_REVIEW_APPROVAL_ENV_NAMES)
def test_production_preflight_requires_explicit_legal_review(name):
    config = commercial_config()
    config[name] = "false"
    assert f"{name}: must be true after legal review" in validate(config)


@pytest.mark.parametrize("name", LEGAL_DECISION_INTEGER_ENV_NAMES)
def test_production_preflight_requires_explicit_legal_day_decisions(name):
    config = commercial_config()
    config[name] = "<review-me>"
    assert f"{name}: explicit 1..9999-day legal decision required" in validate(config)


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("STRIPE_SECRET_KEY", "sk_test_unit_safe_value"),
        ("STRIPE_PUBLISHABLE_KEY", "pk_test_unit_safe_value"),
    ),
)
def test_commercial_bootstrap_blocks_mixed_stripe_modes(name, value):
    config = commercial_config()
    config[name] = value
    assert any(name in finding for finding in validate(config))


def test_sandbox_blocks_live_stripe_credentials():
    config = sandbox_config()
    config["STRIPE_SECRET_KEY"] = "sk_live_unit_safe_value"
    assert any("STRIPE_SECRET_KEY" in finding for finding in validate(config))


@pytest.mark.parametrize("name", _MODULE.STRIPE_MONTHLY_PRICE_ENV_NAMES)
def test_commercial_bootstrap_requires_monthly_live_prices(name):
    config = commercial_config()
    del config[name]
    assert f"{name}: missing or placeholder" in validate(config)


def test_commercial_bootstrap_rejects_annual_pricing():
    config = commercial_config()
    config["STRIPE_ANNUAL_PRICING_ENABLED"] = "true"
    assert "STRIPE_ANNUAL_PRICING_ENABLED: must be false for commercial_bootstrap" in validate(config)


def test_commercial_bootstrap_requires_explicit_annual_pricing_off():
    config = commercial_config()
    config.pop("STRIPE_ANNUAL_PRICING_ENABLED")
    assert "STRIPE_ANNUAL_PRICING_ENABLED: must be false for commercial_bootstrap" in validate(config)


@pytest.mark.parametrize("name", ("GROQ_FREE_ACCOUNT_CONFIRMED", "GROQ_ZDR_CONFIRMED"))
def test_profiles_require_groq_free_and_zdr_confirmations(name):
    config = commercial_config()
    config[name] = "false"
    assert f"{name}: must be true" in validate(config)


def test_paid_ai_policy_is_blocked():
    config = commercial_config()
    config["LLM_COST_POLICY"] = "standard"
    assert "LLM_COST_POLICY: must be free_only or commercial_bounded" in validate(config)


def test_non_allowlisted_model_is_blocked():
    config = commercial_config()
    config["OPENROUTER_MODEL"] = "openai/gpt-4o"
    assert "OPENROUTER_MODEL: model outside free allowlist" in validate(config)


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("GROQ_API_KEY", "gsk_placeholder"),
        ("STRIPE_SECRET_KEY", "sk_live_replace-me"),
        ("STRIPE_WEBHOOK_SECRET", "whsec_xxx"),
    ),
)
def test_placeholder_shaped_production_secrets_are_blocked(name, value):
    config = commercial_config()
    config[name] = value
    assert f"{name}: missing or placeholder" in validate(config)


def test_short_placeholder_key_is_blocked():
    config = commercial_config()
    config["STRIPE_SECRET_KEY"] = "sk_live_no"
    assert "STRIPE_SECRET_KEY: invalid format" in validate(config)


def test_placeholder_database_credentials_are_blocked():
    config = commercial_config()
    config["DATABASE_URL"] = "postgresql://user:pass@host/db?sslmode=require"
    assert "DATABASE_URL: missing or placeholder" in validate(config)


def test_google_business_must_remain_explicitly_disabled():
    config = commercial_config()
    config["GOOGLE_BUSINESS_ENABLED"] = "true"
    assert "GOOGLE_BUSINESS_ENABLED: must be false" in validate(config)


def test_calendar_stays_explicitly_disabled_by_default():
    config = commercial_config()
    del config["GOOGLE_CALENDAR_ENABLED"]
    assert "GOOGLE_CALENDAR_ENABLED: must be explicitly false by default" in validate(config)


def test_calendar_can_be_enabled_with_complete_operator_readiness():
    config = commercial_config()
    config.update({
        "GOOGLE_CALENDAR_ENABLED": "true",
        "GOOGLE_CALENDAR_OPERATIONAL_APPROVED": "true",
        "GOOGLE_CALENDAR_CERTIFICATION_REF": "C03-calendar-cert-2026-10",
        "GOOGLE_CALENDAR_SCHEMA_VERSION": "064",
        "GOOGLE_CALENDAR_WORKER_ENABLED": "true",
        "GOOGLE_CLIENT_ID": "calendar-client.apps.googleusercontent.test",
        "GOOGLE_CLIENT_SECRET": "synthetic-calendar-secret-value",
        "GOOGLE_REDIRECT_URI": "https://melpis.it/api/calendar/oauth2callback",
    })
    assert validate(config) == []


def test_unknown_or_implicit_profile_is_blocked():
    config = commercial_config()
    del config["LAUNCH_PROFILE"]
    assert any("LAUNCH_PROFILE" in finding for finding in validate(config))


def test_unbounded_proxy_configuration_is_blocked():
    config = commercial_config()
    config["TRUSTED_PROXY_CIDRS"] = "0.0.0.0/0"
    assert any("bounded proxy" in finding for finding in validate(config))


@pytest.mark.parametrize("name", IMAGE_REFERENCE_ENV_NAMES)
@pytest.mark.parametrize(
    "value",
    (
        "ghcr.io/melpis/api:sha-0123456789abcdef0123456789abcdef01234567",
        "ghcr.io/melpis/api@sha256:" + "A" * 64,
        "ghcr.io/melpis/api@sha256:" + "a" * 63,
    ),
)
def test_release_preflight_requires_digest_only_image_references(name, value):
    config = commercial_config()
    config[name] = value
    assert f"{name}: must be repository@sha256:<64 lowercase hex>" in validate(config)


def test_temporary_caddy_mode_requires_a_real_temporary_host():
    config = commercial_config()
    config["PUBLIC_HOST"] = ""
    assert "PUBLIC_HOST: missing or placeholder" in validate(config)


@pytest.mark.parametrize("host", ("melpis.it", "app.melpis.it"))
def test_temporary_caddy_mode_rejects_final_hosts(host):
    config = commercial_config()
    config["PUBLIC_HOST"] = host
    assert (
        "PUBLIC_HOST: temporary mode cannot use melpis.it or app.melpis.it"
        in validate(config)
    )


@pytest.mark.parametrize("host", ("https://temporary.melpis.test", "127.0.0.1", "temporary"))
def test_temporary_caddy_mode_requires_a_sane_fqdn(host):
    config = commercial_config()
    config["PUBLIC_HOST"] = host
    assert "PUBLIC_HOST: must be a valid temporary FQDN" in validate(config)


def test_release_preflight_blocks_unknown_caddy_site_mode():
    config = commercial_config()
    config["CADDY_SITE_MODE"] = "temporary-and-final"
    assert "CADDY_SITE_MODE: must be temporary or final" in validate(config)


def test_release_preflight_accepts_explicit_openrouter_free_profile():
    config = sandbox_config()
    config.update({
        "AI_PROVIDER": "openrouter",
        "AI_MODEL": "openrouter/vendor/model:free",
        "OPENROUTER_API_KEY": "offline-unit-safe-value",
        "OPENROUTER_APPROVED_UPSTREAM": "reviewed-upstream",
    })
    for name in tuple(config):
        if name.startswith("OPENROUTER_MODEL"):
            config.pop(name)
    assert validate(config) == []
    config["OPENROUTER_APPROVED_UPSTREAM"] = "upstream,other"
    assert any("OPENROUTER_APPROVED_UPSTREAM" in error for error in validate(config))
    config.pop("OPENROUTER_APPROVED_UPSTREAM")
    assert "OPENROUTER_APPROVED_UPSTREAM: missing or placeholder" in validate(config)
    config["OPENROUTER_APPROVED_UPSTREAM"] = "reviewed-upstream"
    config["AI_MODEL_FALLBACKS"] = "openrouter/vendor/paid"
    assert "AI_MODEL_FALLBACKS: model outside free allowlist" in validate(config)


def test_private_transport_does_not_authorize_release():
    cfg = common_config()
    cfg.pop("META_APP_SECRET")
    cfg.pop("GROQ_API_KEY")
    cfg.pop("STRIPE_WEBHOOK_SECRET")
    cfg.update(APP_ENV="staging", LAUNCH_PROFILE="sandbox", SANDBOX_ONLY="true",
               MELPIS_BACKGROUND_JOBS_ENABLED="false", DEMO_MODE="false",
               TRUSTED_PROXY_CIDRS="172.30.0.2/32", REDIS_URL="redis://valkey:6379/0",
               DATABASE_URL="postgresql://db.internal/test?sslmode=verify-full",
               PUBLIC_APP_URL="https://temporary.melpis.test", CORS_ORIGINS="https://temporary.melpis.test")
    assert _MODULE.validate_staging_transport(cfg) == []
    assert validate(cfg)
    for name, value in {"APP_ENV": "production", "MELPIS_BACKGROUND_JOBS_ENABLED": "true",
                        "OPENROUTER_API_KEY": "sensitive-fixture", "STRIPE_SECRET_KEY": "sensitive-fixture",
                        "TRUSTED_PROXY_CIDRS": "172.30.0.0/24", "AUTH_COOKIE_SECURE": "false",
                        "DATABASE_URL": "postgresql://db.internal/test?sslmode=require",
                        "CADDY_SITE_MODE": "final", "GOOGLE_CALENDAR_ENABLED": "true"}.items():
        errors = _MODULE.validate_staging_transport({**cfg, name: value})
        assert errors and "sensitive-fixture" not in str(errors)
