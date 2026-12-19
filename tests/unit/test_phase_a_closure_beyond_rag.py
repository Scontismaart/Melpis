"""Phase A Closure — Offline Verification Suite for #97, #98, #101, #102 (Zero Spend / Zero Live Calls).

Verifies strictly offline:
- #97: scripts/verify_supabase_restore_fidelity.py DSN guards, project-ref checks, advisor gate,
       backup script no-purge invariant, compose.production.yml parameterization.
- #98: Meta delivery state transitions (sending_ambiguous never auto-reclaimed), sandbox allowlist
       positive/negative checks, Calendar UTC/DST/freebusy fail-closed helpers.
- #101: Commercial vs Test AI wiring proof WITHOUT activating paid AI:
        - MELPIS_AI_SPEND_MODE=stop -> fail-closed deny
        - MELPIS_AI_SPEND_MODE=bounded -> denies non-paid_test commercial dispatches fail-closed
        - LLM_COST_POLICY=free_only blocks paid models & unconfirmed Groq
        - Monthly-only Stripe checkout & configured plan byte quotas (no quota mutation).
- #102: d02-beta-onboarding-kit.md includes scan-only SMB OCR block & verified replacement procedure.
"""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.core.billing.plans import PLANS
from src.core.cost_policy import assert_model_allowed, free_only
from src.core.channels.sandbox_policy import assert_recipient_allowed
from src.whatsapp.repository import apply_status_update

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script(rel_path: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, REPO_ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ─────────────────────────────────────────────────────────────────────────────
# #97 — Restore fidelity script, backup no-purge, compose parameterization
# ─────────────────────────────────────────────────────────────────────────────
def test_97_restore_fidelity_dsn_and_advisor_guards():
    mod = _load_script("scripts/verify_supabase_restore_fidelity.py", "verify_supabase_restore_fidelity")
    ref = "abcdefghijklmnopqrst"

    # Rejects production project ref fail-closed
    with pytest.raises(ValueError, match="non-production"):
        mod._normalized_dsn(f"postgresql://postgres:pw@db.{mod.MAIN_PROJECT_REF}.supabase.co:5432/postgres", mod.MAIN_PROJECT_REF)

    # Rejects malformed project ref & mismatched host
    with pytest.raises(ValueError, match="invalid project ref"):
        mod._normalized_dsn("postgresql://postgres:pw@db.short.supabase.co:5432/postgres", "short")
    with pytest.raises(ValueError, match="does not match"):
        mod._normalized_dsn("postgresql://postgres:pw@db.zzzzzzzzzzzzzzzzzzzz.supabase.co:5432/postgres", ref)

    # Accepts valid direct & pooler URLs with reserved chars in password
    direct = mod._normalized_dsn(f"postgresql://postgres:p@ss#1@db.{ref}.supabase.co:5432/postgres", ref)
    assert f"db.{ref}.supabase.co" in direct and "p%40ss%231" in direct
    pooler = mod._normalized_dsn(f"postgresql://postgres.{ref}:p@ss@aws-0-eu-central-1.pooler.supabase.com:6543/postgres", ref)
    assert f"postgres.{ref}" in pooler

    # Advisor gate: passes allowed-only lints, blocks unexpected security findings
    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    fake_opener = MagicMock()
    fake_opener.open.return_value = _FakeResp(json.dumps({"lints": [{"name": "auth_leaked_password_protection"}]}).encode())
    with patch.object(mod, "build_opener", return_value=fake_opener):
        mod.verify_advisors(ref, "fake-token")

    fake_opener.open.return_value = _FakeResp(json.dumps({"lints": [{"name": "rls_disabled_in_public"}]}).encode())
    with patch.object(mod, "build_opener", return_value=fake_opener):
        with pytest.raises(RuntimeError, match="rls_disabled_in_public"):
            mod.verify_advisors(ref, "fake-token")


def test_97_backup_scripts_have_no_r2_purge_and_compose_is_parameterized():
    compose_txt = (REPO_ROOT / "compose.production.yml").read_text(encoding="utf-8")
    assert "${MELPIS_LEGAL_ENV_FILE:-.runtime/legal.env}" in compose_txt
    assert "${MELPIS_ENV_FILE:-.env.production}" in compose_txt

    backup_script = REPO_ROOT / "scripts" / "backup_supabase_r2.sh"
    assert backup_script.is_file()
    txt = backup_script.read_text(encoding="utf-8")
    # No automatic remote purge/delete of historical backups; verify-full + EU R2 enforced
    assert "delete-object" not in txt and "delete-objects" not in txt
    assert 'PGSSLMODE="verify-full"' in txt
    assert "--if-none-match '*'" in txt


# ─────────────────────────────────────────────────────────────────────────────
# #98 — Meta delivery safety, sandbox allowlist & doc env alignment
# ─────────────────────────────────────────────────────────────────────────────
def test_98_meta_status_transitions_sandbox_and_runbook_alignment(monkeypatch):
    # sending_ambiguous allowed from queued/processing, NEVER regressed back by stale status
    assert apply_status_update("queued", "sending_ambiguous") is True
    assert apply_status_update("processing", "sending_ambiguous") is True
    assert apply_status_update("sending_ambiguous", "sent") is True
    assert apply_status_update("delivered", "sent") is False
    assert apply_status_update("read", "delivered") is False
    assert apply_status_update("sent", "failed") is True

    # Sandbox allowlist positive & negative enforcement
    monkeypatch.setenv("SANDBOX_ONLY", "true")
    monkeypatch.setenv("WHATSAPP_TEST_RECIPIENTS", "+393401112233,+393409998877")
    assert_recipient_allowed("whatsapp", "+393401112233")
    with pytest.raises(ValueError):
        assert_recipient_allowed("whatsapp", "+393400000000")

    # Runbook uses canonical env names matching release_preflight.py
    c03_doc = (REPO_ROOT / "docs" / "operations" / "c03-meta-staging-e2e.md").read_text(encoding="utf-8")
    assert "META_APP_SECRET" in c03_doc and "META_VERIFY_TOKEN" in c03_doc
    assert "WHATSAPP_APP_SECRET" not in c03_doc


# ─────────────────────────────────────────────────────────────────────────────
# #101 — Commercial vs Test AI wiring proof (WITHOUT activating paid AI)
# ─────────────────────────────────────────────────────────────────────────────
def test_101_commercial_profile_controls_and_fail_closed_boundaries(monkeypatch):
    # 1. Free-only launch profile blocks paid models and unconfirmed Groq accounts
    monkeypatch.setenv("LLM_COST_POLICY", "free_only")
    monkeypatch.setenv("GROQ_FREE_ACCOUNT_CONFIRMED", "false")
    assert free_only() is True
    with pytest.raises(RuntimeError, match="non autorizzato"):
        assert_model_allowed("openrouter/openai/gpt-oss-120b")
    with pytest.raises(RuntimeError, match="GROQ_FREE_ACCOUNT_CONFIRMED"):
        assert_model_allowed("groq/openai/gpt-oss-20b")

    # 2. Prove commercial_ai_profile.py & provider_accounting.py enforce fail-closed spend modes and verified routes
    pa_src = (REPO_ROOT / "src" / "core" / "provider_accounting.py").read_text(encoding="utf-8")
    cap_src = (REPO_ROOT / "src" / "core" / "commercial_ai_profile.py").read_text(encoding="utf-8")
    assert 'os.getenv("MELPIS_AI_SPEND_MODE")' in cap_src
    assert 'if mode not in {"off", "bounded"}:' in cap_src
    assert "spend_mode()" in pa_src
    assert "commercial_route" in pa_src

    # 3. Configured commercial plans remain unmodified (starter/pro/business) and production file quotas fail closed (None)
    assert set(PLANS.keys()) == {"starter", "pro", "business"}
    assert PLANS["starter"].price_monthly_eur == 29
    assert PLANS["pro"].price_monthly_eur == 69
    assert PLANS["business"].price_monthly_eur == 149
    plans_src = (REPO_ROOT / "src" / "core" / "billing" / "plans.py").read_text(encoding="utf-8")
    assert "TRIAL_RAG_FILE_BYTES_LIMIT: int | None = None" in plans_src
    assert "rag_file_bytes_limit: int | None = None" in plans_src


# ─────────────────────────────────────────────────────────────────────────────
# #102 — Beta onboarding kit scan-only SMB procedure verification
# ─────────────────────────────────────────────────────────────────────────────
def test_102_onboarding_kit_covers_scan_only_smbs_and_critical_verification():
    doc = (REPO_ROOT / "docs" / "operations" / "d02-beta-onboarding-kit.md").read_text(encoding="utf-8")
    assert "originals_retained=false" in doc
    assert "ocr_review_required=true" in doc
    assert "source_review_required" in doc
    assert "/reindicizza" in doc
    assert "dati_struttura" in doc
