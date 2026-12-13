"""Offline tests only. Never invoke the paid dispatcher or access real claims."""

import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest

from src.core.openrouter_paid_test import BEDROCK_ENDPOINT_ID, UPSTREAM

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "openrouter_121_experiment.py"
_SPEC = importlib.util.spec_from_file_location("openrouter_121_experiment", _PATH)
runner = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runner)


def test_predecessor_approval_cannot_activate_new_protocol(tmp_path, monkeypatch):
    workspace = uuid4()
    original = tmp_path / f"{workspace}.claim"
    original.write_text(json.dumps({"workspace_id": str(workspace), "run_id": str(uuid4())}), encoding="utf-8")
    monkeypatch.setattr(runner, "state_directory", lambda: tmp_path)
    monkeypatch.setattr(runner.sys, "argv", ["test", "--execute", "--organization", "org", "--workspace", str(workspace)])
    monkeypatch.setattr(runner.sys.stdin, "isatty", lambda: True)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setattr("builtins.input", lambda _: "AUTORIZZO UNA POST MELPIS 121")
    monkeypatch.setattr(runner, "getpass", lambda _: pytest.fail("No secret prompt without fresh approval"))
    assert runner.main() == 1
    assert list(tmp_path.iterdir()) == [original]


def test_fixed_successor_slot_is_single_use_and_preserves_original(tmp_path):
    workspace, previous, current = uuid4(), uuid4(), uuid4()
    original = tmp_path / f"{workspace}.claim"
    prior = json.dumps({"workspace_id": str(workspace), "run_id": str(previous)})
    original.write_text(prior, encoding="utf-8")
    with pytest.raises(runner.ExperimentError):
        runner.claim_workspace(tmp_path, workspace, previous)
    runner.claim_workspace(tmp_path, workspace, current)
    successor = tmp_path / f"{workspace}.receipt-v2.claim"
    expected = {"workspace_id": str(workspace), "run_id": str(current),
                "protocol": "receipt-v2", "predecessor": str(previous)}
    assert json.loads(successor.read_text(encoding="utf-8")) == expected
    with pytest.raises(runner.ExperimentError):
        runner.claim_workspace(tmp_path, workspace, uuid4())
    assert json.loads(successor.read_text(encoding="utf-8")) == expected
    assert original.read_text(encoding="utf-8") == prior


def test_successor_rejects_missing_malformed_or_other_workspace(tmp_path):
    workspace = uuid4()
    original = tmp_path / f"{workspace}.claim"
    for data in (None, "{}", "bad", json.dumps({"workspace_id": str(uuid4()), "run_id": str(uuid4())})):
        if data is not None:
            original.write_text(data, encoding="utf-8")
        with pytest.raises(runner.ExperimentError):
            runner.claim_workspace(tmp_path, workspace, uuid4())
    assert not list(tmp_path.glob("*.receipt-v2.claim"))


def test_runner_reports_observed_evidence_only_and_distinguishes_http_errors():
    metadata = {
        "openrouter_paid_test_route": {
            "experimental": True, "upstream": UPSTREAM, "endpoint_id": BEDROCK_ENDPOINT_ID,
        },
        "controlled_fault": True, "accounting_status": "recorded",
        "reconciliation_source": "openrouter_generation_api",
        "endpoint_id": BEDROCK_ENDPOINT_ID, "service_tier": "default", "tier_source": "chat",
    }
    assert runner.receipt_evidence(metadata, "verified") == {
        "controlled_fault": True, "authenticated_endpoint_id": BEDROCK_ENDPOINT_ID,
        "authenticated_service_tier": "default", "mapped_upstream": UPSTREAM, "tier_source": "chat",
    }
    for field in ("controlled_fault", "accounting_status", "reconciliation_source", "endpoint_id", "service_tier"):
        with pytest.raises(runner.ExperimentError):
            runner.receipt_evidence({k: v for k, v in metadata.items() if k != field}, "verified")
    for overrides in ({"endpoint_id": str(uuid4())}, {"service_tier": "priority"},
                      {"controlled_fault": 1}, {"provider_http_error": {"status": 400}}):
        with pytest.raises(runner.ExperimentError):
            runner.receipt_evidence({**metadata, **overrides}, "verified")
    failed = runner.receipt_evidence({"provider_http_error": {"status": 400}}, "uncertain")
    assert failed["controlled_fault"] is False
    assert failed["provider_http_error"]["status"] == 400
    assert "authenticated_endpoint_id" not in failed and "authenticated_service_tier" not in failed


def test_text_cost_report_never_invents_tier_or_echoes_untrusted_fields():
    metadata = {
        "openrouter_paid_test_route": {
            "experimental": True, "upstream": UPSTREAM, "endpoint_id": BEDROCK_ENDPOINT_ID,
        },
        "controlled_fault": True, "accounting_status": "recorded",
        "reconciliation_source": "openrouter_generation_api",
        "endpoint_id": BEDROCK_ENDPOINT_ID, "service_tier": None, "tier_source": "unreported",
        "receipt_policy": "text-cost-v1", "unreported_counters": ["num_fetches"],
    }
    proof = runner.receipt_evidence(metadata, "verified")
    assert proof["authenticated_service_tier"] is None and proof["tier_source"] == "unreported"
    assert proof["unreported_counters"] == ["num_fetches"]
    for change in ({"service_tier": "default"}, {"chat_service_tier": "priority"},
                   {"receipt_policy": None}, {"unreported_counters": ["untrusted"]}):
        with pytest.raises(runner.ExperimentError):
            runner.receipt_evidence({**metadata, **change}, "verified")


def test_latest_recovery_grant_requires_exact_server_epoch_and_worker(monkeypatch):
    from dataclasses import replace

    from src.core.openrouter_paid_test import OpenRouterPaidTest, verify_paid_dispatch

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("SANDBOX_ONLY", "true")
    scope = OpenRouterPaidTest(
        uuid4(), uuid4(), uuid4(), "synthetic-workspace", "synthetic-test-only", True,
        "org-test", recovery_only=(uuid4(), "gen-synthetic"), recovery_parent=uuid4(),
        receipt_policy="text-cost-v2",
    )
    assert scope.prior_recovery_epoch == 4
    for invalid in (3, 4, 6, True, 5.0, "5"):
        with pytest.raises(RuntimeError):
            replace(scope, recovery_epoch=invalid)
    with pytest.raises(RuntimeError):
        replace(scope, recovery_epoch=5, recovery_parent=None)
    renewed = replace(scope, recovery_epoch=5)
    assert renewed.prior_recovery_epoch == 5
    with pytest.raises(RuntimeError, match="Invalid paid Test scope"):
        verify_paid_dispatch(renewed, [], 1000)
