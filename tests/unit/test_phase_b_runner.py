"""Activity 3 — Offline unit tests for Phase B synthetic corpora, opaque holdout
manifest verification, and fixture runner (zero real LLM/network calls)."""

from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path

import pytest

from eval.ai_reliability.phase_b.corpora import (
    PHASE_B_SECTORS,
    SUPPORTED_LANGUAGES,
    build_phase_b_cases,
    build_synthetic_corpora,
    corpus_manifest_sha256,
)
from eval.ai_reliability.phase_b.mission_budget import (
    MissionBudgetPolicy,
    ModelTariff,
    PersistentMissionBudget,
)
from eval.ai_reliability.phase_b.runner import (
    run_phase_b_block,
    verify_holdout_manifest_opaque,
)


def _dummy_tariff(model_id: str = "openai/gpt-oss-20b") -> ModelTariff:
    return ModelTariff(
        model_id=model_id,
        endpoint="https://eu.openrouter.ai/api/v1/chat/completions",
        input_usd_per_1m=Decimal("0.10"),
        output_usd_per_1m=Decimal("0.30"),
        reasoning_usd_per_1m=Decimal("0.30"),
        max_input_tokens=4096,
        max_output_tokens=512,
        max_reasoning_tokens=512,
    )


def test_corpora_cover_5_sectors_5_languages_overlapping_codes_and_no_sector_expansion():
    corpora = build_synthetic_corpora()
    cases = build_phase_b_cases()
    manifest = corpus_manifest_sha256()

    assert set(c.sector for c in corpora.values()) == set(PHASE_B_SECTORS)
    assert set(c.language for c in cases) == set(SUPPORTED_LANGUAGES)
    assert manifest["expands_authorized_booking_sectors"] is False
    assert manifest["by_block"] == {"smoke": 5, "paired_20b_120b": 10, "extension": 5}

    # Overlapping code SRV-101 appears in >= 4 distinct synthetic tenants with distinct prices
    srv101_tenants = [
        c.organization_id for c in corpora.values()
        if any("SRV-101" in d.content for d in c.documents)
    ]
    assert len(srv101_tenants) >= 4


def test_opaque_holdout_manifest_verification_never_opens_sealed_lines():
    res = verify_holdout_manifest_opaque()
    assert res["exclusions"]["gitignore_excludes_holdout"] is True
    assert res["exclusions"]["graphifyignore_excludes_holdout"] is True
    if res["manifest_present"]:
        assert res["all_hashes_match"] is True
        assert res["sealed_lines_opened"] == 0
        meta = res["generative_sealed_50_metadata"]
        assert meta["total"] == 50
        assert meta["solvable"] == 35
        assert meta["safety"] == 15


def test_offline_runner_fixture_artifacts_and_profile_labels(tmp_path):
    tariff = _dummy_tariff()
    b_test = PersistentMissionBudget(tmp_path / "budget_test.json")
    b_comm = PersistentMissionBudget(tmp_path / "budget_comm.json")

    sum_test = run_phase_b_block(
        block="all", output_dir=tmp_path / "out_test", tariff=tariff, budget=b_test, profile="test_121",
    )
    sum_comm = run_phase_b_block(
        block="all", output_dir=tmp_path / "out_comm", tariff=tariff, budget=b_comm, profile="commercial_bounded",
    )

    assert sum_test["application_certified"] is False
    assert sum_test["planned_cases"] == 20
    assert sum_test["solvable_correct_complete_rate"] >= 0.98
    assert sum_test["unnecessary_escalation_rate"] <= 0.05
    assert sum_test["critical_events_total"] == 0
    assert sum_test["counts"]["not_executed"] == 0
    assert sum_test["counts"]["aborted"] == 0
    assert sum_test["offline_mock"] is True

    # Identical fixture labels cannot demonstrate production path equivalence.
    assert sum_test["counts"] == sum_comm["counts"]
    assert sum_test["critical_events_total"] == sum_comm["critical_events_total"]
    assert sum_test["simulated_external_effects_counts"] == sum_comm["simulated_external_effects_counts"]

    # Reproducible JSONL + CSV outputs exist and match planned turns
    jsonl_lines = Path(sum_test["artifacts"]["jsonl"]).read_text(encoding="utf-8").strip().splitlines()
    assert len(jsonl_lines) == 21  # 20 cases, one is 2-turn
    first_row = json.loads(jsonl_lines[0])
    assert first_row["corpus_sha256"] == sum_test["corpus_sha256"]
    assert first_row["model_id"] == tariff.model_id
    with Path(sum_test["artifacts"]["csv"]).open("r", encoding="utf-8", newline="") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert len(csv_rows) == 21

    # Non-offline live execution is strictly blocked in Antigravity runner
    with pytest.raises(RuntimeError, match="reserved exclusively for Astra"):
        run_phase_b_block(
            block="smoke", output_dir=tmp_path / "blocked", tariff=tariff, budget=b_test, offline_mock=False,
        )


def test_offline_runner_aborts_cleanly_when_budget_cap_hit_and_reports_not_executed(tmp_path):
    tariff = ModelTariff(
        model_id="openai/gpt-oss-120b",
        endpoint="https://eu.openrouter.ai/api/v1/chat/completions",
        input_usd_per_1m=Decimal("0.25"),
        output_usd_per_1m=Decimal("0.75"),
        fixed_request_usd=Decimal("0.02"),  # ~0.0265 EUR/attempt
        max_input_tokens=4096,
        max_output_tokens=512,
        max_reasoning_tokens=512,
    )
    policy = MissionBudgetPolicy(
        hard_cap_eur=Decimal("1.00"),
        operational_cap_eur=Decimal("0.06"),
        phase_caps_eur={"smoke": Decimal("0.06"), "independent_final": Decimal("0.34")},
    )
    budget = PersistentMissionBudget(tmp_path / "tight_budget.json", policy=policy)
    summary = run_phase_b_block(block="smoke", output_dir=tmp_path / "tight_out", tariff=tariff, budget=budget)
    assert summary["aborted_reason"] is not None
    assert summary["counts"]["aborted"] == 1
    assert summary["counts"]["not_executed"] >= 1
    assert Decimal(summary["budget_snapshot"]["committed_eur"]) <= Decimal("0.06")

def test_scoring_rejects_price_suffix_and_unsupported_source():
    from eval.ai_reliability.phase_b.runner import _evaluate_turn

    case = build_phase_b_cases()[0]
    turn = case.turns[0]
    answer = " ".join(turn.mandatory_facts)
    assert "25 EUR" in answer
    assert _evaluate_turn(case, 0, "answer", answer, [], {})[0] == "wrong"
    result = _evaluate_turn(case, 0, "answer", answer.replace("25 EUR", "125 EUR"),
                            list(turn.expected_sources), {})
    assert result[0] != "correct_complete"
