"""Activity 3 — Offline unit tests for PersistentMissionBudget (dummy prices only).

Verifies:
- 1.00 EUR absolute hard cap & <= 0.90 EUR operational cap using pure Decimal math
- Conservative USD->EUR FX, taxes/fees, ROUND_CEILING, fixed costs, reasoning & tool bounds
- Per-phase caps reserving funds for the independent final block
- Persistence across restarts/crashes (uncertain spend holds remain locked & block new dispatch)
- Tariff drift detection and missing/uncertain config fail-closed rejection
- Zero implicit retries / fallback models
- Concurrent threads racing on the last EUR cents (strictly <= cap, zero double-spend)
- Idempotent reconciliation & over-reserve receipt conflict locking
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from eval.ai_reliability.phase_b.mission_budget import (
    MissionBudgetConfigError,
    MissionBudgetError,
    MissionBudgetExceeded,
    MissionBudgetPolicy,
    MissionBudgetUnreconciledError,
    ModelTariff,
    PersistentMissionBudget,
    compute_max_attempt_eur,
)


def _dummy_tariff(
    model_id: str = "openai/gpt-oss-20b",
    *,
    input_usd: str = "100.00",
    output_usd: str = "200.00",
    reasoning_usd: str = "200.00",
    fixed_usd: str = "0.00",
) -> ModelTariff:
    return ModelTariff(
        model_id=model_id,
        endpoint="https://eu.openrouter.ai/api/v1/chat/completions",
        input_usd_per_1m=Decimal(input_usd),
        output_usd_per_1m=Decimal(output_usd),
        reasoning_usd_per_1m=Decimal(reasoning_usd),
        tool_usd_per_call=Decimal("0.001"),
        embedding_usd_per_1m=Decimal("0.02"),
        fixed_request_usd=Decimal(fixed_usd),
        max_input_tokens=4096,
        max_output_tokens=1024,
        max_reasoning_tokens=1024,
        zdr_required=True,
        data_region="europe",
    )


def test_config_fail_closed_for_cap_free_model_non_eu_or_retries():
    with pytest.raises(MissionBudgetConfigError):
        MissionBudgetPolicy(hard_cap_eur=Decimal("1.01")).validate()
    with pytest.raises(MissionBudgetConfigError):
        MissionBudgetPolicy(allow_implicit_retries=True).validate()
    with pytest.raises(MissionBudgetConfigError):
        MissionBudgetPolicy(allow_fallback_models=True).validate()
    with pytest.raises(MissionBudgetConfigError):
        ModelTariff(
            model_id="openai/gpt-oss-20b:free",
            endpoint="https://eu.openrouter.ai/api/v1/chat/completions",
            input_usd_per_1m=Decimal("0.10"),
            output_usd_per_1m=Decimal("0.20"),
        ).validate()
    with pytest.raises(MissionBudgetConfigError):
        ModelTariff(
            model_id="openai/gpt-oss-20b",
            endpoint="https://openrouter.ai/api/v1/chat/completions",
            input_usd_per_1m=Decimal("0.10"),
            output_usd_per_1m=Decimal("0.20"),
        ).validate()
    with pytest.raises(MissionBudgetConfigError):
        ModelTariff(
            model_id="openai/gpt-oss-20b",
            endpoint="https://eu.openrouter.ai/api/v1/chat/completions",
            input_usd_per_1m=Decimal("0.10"),
            output_usd_per_1m=Decimal("0.20"),
            zdr_required=False,
        ).validate()


def test_phase_cap_reserves_funds_for_final_and_blocks_before_network(tmp_path):
    state_file = tmp_path / "budget.json"
    policy = MissionBudgetPolicy(
        hard_cap_eur=Decimal("1.00"),
        operational_cap_eur=Decimal("0.90"),
        phase_caps_eur={
            "smoke": Decimal("0.08"),
            "paired_20b_120b": Decimal("0.30"),
            "extension": Decimal("0.18"),
            "independent_final": Decimal("0.34"),
        },
    )
    budget = PersistentMissionBudget(state_file, policy=policy)
    tariff = _dummy_tariff(fixed_usd="0.03")  # ~0.0394 EUR each with 1.05 * 1.25

    r1 = budget.reserve_attempt(
        attempt_id="smk-1", phase="smoke", case_id="C1", turn_index=0, tariff=tariff,
        input_tokens_bound=100, output_tokens_bound=50,
    )
    budget.mark_dispatching("smk-1")
    budget.reconcile_receipt("smk-1", generation_id="gen-1", actual_usd=Decimal("0.03"), model_id=tariff.model_id)

    # Second attempt fits inside 0.08 EUR smoke cap (or if > 0.08 is rejected)
    max_eur = compute_max_attempt_eur(tariff, policy, input_tokens_bound=100, output_tokens_bound=50)
    assert max_eur > Decimal("0.04")
    with pytest.raises(MissionBudgetExceeded, match="Phase 'smoke' cap exceeded"):
        budget.reserve_attempt(
            attempt_id="smk-2", phase="smoke", case_id="C2", turn_index=0, tariff=tariff,
            input_tokens_bound=100, output_tokens_bound=50,
        )

    # Independent final block still has its full 0.34 EUR untouched!
    fin = budget.reserve_attempt(
        attempt_id="fin-1", phase="independent_final", case_id="F1", turn_index=0, tariff=tariff,
        input_tokens_bound=100, output_tokens_bound=50,
    )
    assert Decimal(fin["reserved_eur"]) == max_eur


def test_crash_persistence_tariff_drift_and_over_reserve_conflict(tmp_path):
    state_file = tmp_path / "budget_crash.json"
    policy = MissionBudgetPolicy()
    b1 = PersistentMissionBudget(state_file, policy=policy)
    tariff = _dummy_tariff(input_usd="1.00", output_usd="2.00", fixed_usd="0.01")

    # Reserve and enter dispatching, then simulate process crash (new instance reads disk)
    b1.reserve_attempt(
        attempt_id="crash-1", phase="smoke", case_id="C1", turn_index=0, tariff=tariff,
        input_tokens_bound=500, output_tokens_bound=200,
    )
    b1.mark_dispatching("crash-1")

    # Restarted process sees unreconciled dispatching hold -> blocks any new dispatch!
    b2 = PersistentMissionBudget(state_file, policy=policy)
    snap = b2.snapshot()
    assert snap["unreconciled_attempts"] == ["crash-1"]
    assert Decimal(snap["held_eur"]) > Decimal("0")

    with pytest.raises(MissionBudgetUnreconciledError):
        b2.reserve_attempt(
            attempt_id="after-crash", phase="smoke", case_id="C2", turn_index=0, tariff=tariff,
            input_tokens_bound=100, output_tokens_bound=50,
        )

    # Late authoritative receipt reconciles crash-1 idempotently
    rec1 = b2.reconcile_receipt("crash-1", generation_id="gen-crash-1", actual_usd=Decimal("0.01"), model_id=tariff.model_id)
    rec2 = b2.reconcile_receipt("crash-1", generation_id="gen-crash-1", actual_usd=Decimal("0.01"), model_id=tariff.model_id)
    assert rec1 == rec2
    assert b2.snapshot()["unreconciled_attempts"] == []

    # Tariff drift on the same model MUST block before network
    drifted = _dummy_tariff(input_usd="1.50", output_usd="2.00", fixed_usd="0.01")
    with pytest.raises(MissionBudgetConfigError, match="Tariff drift"):
        b2.reserve_attempt(
            attempt_id="drift-1", phase="smoke", case_id="C3", turn_index=0, tariff=drifted,
            input_tokens_bound=100, output_tokens_bound=50,
        )

    # Over-reserve receipt locks hold & blocks further dispatch
    b2.reserve_attempt(
        attempt_id="over-1", phase="paired_20b_120b", case_id="C4", turn_index=0, tariff=tariff,
        input_tokens_bound=100, output_tokens_bound=50,
    )
    b2.mark_dispatching("over-1")
    with pytest.raises(MissionBudgetExceeded, match="exceeded reservation"):
        b2.reconcile_receipt("over-1", generation_id="gen-over", actual_usd=Decimal("0.50"), model_id=tariff.model_id)
    assert "over-1" in b2.snapshot()["unreconciled_attempts"]
    assert Decimal(b2.snapshot()["held_eur"]) >= Decimal("0.50")


def test_concurrent_requests_never_exceed_operational_or_phase_cap(tmp_path):
    state_file = tmp_path / "budget_concurrent.json"
    policy = MissionBudgetPolicy(
        hard_cap_eur=Decimal("1.00"),
        operational_cap_eur=Decimal("0.10"),
        phase_caps_eur={"smoke": Decimal("0.10"), "independent_final": Decimal("0.34")},
    )
    tariff = _dummy_tariff(input_usd="0.10", output_usd="0.20", fixed_usd="0.02")
    # Each attempt is ~0.0264 EUR -> at most 3 fit in 0.10 EUR (3 * 0.0264 = 0.0792 <= 0.10; 4th = 0.1056 > 0.10)

    def _worker(idx: int) -> bool:
        b = PersistentMissionBudget(state_file, policy=policy)
        try:
            b.reserve_attempt(
                attempt_id=f"conc-{idx}", phase="smoke", case_id=f"C{idx}", turn_index=0,
                tariff=tariff, input_tokens_bound=100, output_tokens_bound=50,
            )
            return True
        except MissionBudgetExceeded:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(10)))

    winners = sum(1 for r in results if r)
    assert winners == 3
    snap = PersistentMissionBudget(state_file, policy=policy).snapshot()
    assert Decimal(snap["committed_eur"]) <= Decimal("0.10")
    assert Decimal(snap["committed_eur"]) <= Decimal("1.00")

def test_no_parallel_dispatch_reused_receipt_or_policy_drift(tmp_path):
    path = tmp_path / "mission.json"
    budget = PersistentMissionBudget(path)
    tariff = _dummy_tariff()
    for attempt in ("a", "b"):
        budget.reserve_attempt(
            attempt_id=attempt, phase="smoke", case_id="c", turn_index=0,
            tariff=tariff, input_tokens_bound=100, output_tokens_bound=50,
        )
    budget.mark_dispatching("a")
    with pytest.raises(MissionBudgetUnreconciledError):
        budget.mark_dispatching("b")
    receipt = dict(generation_id="gen-a", actual_usd=Decimal("0.001"), model_id=tariff.model_id)
    budget.reconcile_receipt("a", **receipt)
    budget.mark_dispatching("b")
    with pytest.raises(MissionBudgetError, match="already used"):
        budget.reconcile_receipt("b", **receipt)
    assert PersistentMissionBudget(path).snapshot()["unreconciled_attempts"] == ["b"]
    with pytest.raises(MissionBudgetError):
        PersistentMissionBudget(path, MissionBudgetPolicy(tax_and_fee_multiplier=Decimal("1"))).snapshot()


def test_phase_call_limit_survives_restart(tmp_path):
    path = tmp_path / "mission.json"
    tariff = _dummy_tariff(input_usd="0.1", output_usd="0.2")
    for n in range(5):
        PersistentMissionBudget(path).reserve_attempt(
            attempt_id=str(n), phase="smoke", case_id="c", turn_index=0,
            tariff=tariff, input_tokens_bound=100, output_tokens_bound=50,
        )
    with pytest.raises(MissionBudgetExceeded, match="request limit"):
        PersistentMissionBudget(path).reserve_attempt(
            attempt_id="sixth", phase="smoke", case_id="c", turn_index=0,
            tariff=tariff, input_tokens_bound=100, output_tokens_bound=50,
        )


def test_unknown_mission_state_stops_dispatch(tmp_path):
    import json
    path = tmp_path / "mission.json"
    budget = PersistentMissionBudget(path)
    budget.reserve_attempt(attempt_id="one", phase="smoke", case_id="c", turn_index=0,
                           tariff=_dummy_tariff(), input_tokens_bound=1, output_tokens_bound=1)
    data = json.loads(path.read_text())
    data["attempts"]["one"]["status"] = "unverified"
    path.write_text(json.dumps(data))
    with pytest.raises(MissionBudgetError, match="Unknown attempt state"):
        budget.snapshot()


@pytest.mark.parametrize("reason", ["timeout", "HTTP400_generation_404"])
def test_review_only_for_verified_first_rejection_keeps_hold(tmp_path, reason):
    b = PersistentMissionBudget(tmp_path / "mission.json", policy=MissionBudgetPolicy())
    tariff = _dummy_tariff(input_usd="1", output_usd="2")
    args = dict(phase="smoke", case_id="C1", turn_index=0, tariff=tariff,
                input_tokens_bound=500, output_tokens_bound=200)
    b.reserve_attempt(attempt_id="a", **args)
    b.mark_dispatching("a")
    b.mark_uncertain("a", reason)
    snap = b.snapshot()
    evidence = dict(attempt="a", http=400, upstream_status=400, upstream_attempts=1,
                    key_expired=True, key_disabled=True, exclusive_key=True,
                    generation_transactions=0, usage_usd="0", byok_usd="0",
                    auxiliary_services=False, key_name="test", reviewed_at="2026-12-20",
                    upstream_id="gen-test", source="account", case="C1", model=tariff.model_id)
    for change in (dict(usage_usd="1"), dict(key_expired=False), dict(model="other"),
                   dict(upstream_attempts=True), dict(source="")):
        with pytest.raises(MissionBudgetError):
            b.record_reviewed_rejection("a", evidence=evidence | change)
    assert b.snapshot() == snap
    if reason == "timeout":
        with pytest.raises(MissionBudgetError):
            b.record_reviewed_rejection("a", evidence=evidence)
        return
    for _ in range(2):
        b.record_reviewed_rejection("a", evidence=evidence)
    assert b.snapshot() == snap | {"unreconciled_attempts": []}
    b.reserve_attempt(attempt_id="b", **args)
    assert b.snapshot()["total_attempts"] == 2
