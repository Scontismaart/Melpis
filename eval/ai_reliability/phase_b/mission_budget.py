"""Persistent cumulative EUR mission budget guard for Phase B (Astra).

Enforces:
- Absolute all-inclusive hard cap <= 1.00 EUR (default operational cap <= 0.90 EUR).
- Pure Decimal accounting with ROUND_CEILING to 0.0001 EUR.
- Conservative USD->EUR FX, taxes/VAT/FX fees, fixed per-request surcharges,
  hidden billable reasoning tokens, tools, retries, embeddings, and all turns.
- Per-phase budget ceilings that reserve funds for the final blind block.
- Pre-network fail-closed reservation persisted atomically with cross-process
  file locking across crashes, restarts, models, and concurrent workers.
- Refusal before network if max cost is uncovered, config is uncertain, tariff
  drifted from the locked snapshot, or prior spend is unreconciled.
- Zero implicit retries or fallback routes.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path
from typing import Any

EUR_QUANT = Decimal("0.0001")
ABSOLUTE_HARD_CAP_EUR = Decimal("1.00")
DEFAULT_OPERATIONAL_CAP_EUR = Decimal("0.90")

DEFAULT_PHASE_CAPS_EUR: dict[str, Decimal] = {
    "smoke": Decimal("0.08"),
    "paired_20b_120b": Decimal("0.30"),
    "extension": Decimal("0.18"),
    "independent_final": Decimal("0.34"),
}


# Per model, a single pass through the offline fixtures. The final limit
# applies across all models to prevent double use of the independent sample.
PHASE_CALL_LIMITS = {"smoke": 5, "paired_20b_120b": 11, "extension": 5, "independent_final": 50}


class MissionBudgetError(RuntimeError):
    """Fail-closed error halting Phase B before any network dispatch."""


class MissionBudgetExceeded(MissionBudgetError):
    """Raised when operational, absolute, or per-phase EUR cap would be exceeded."""


class MissionBudgetConfigError(MissionBudgetError):
    """Raised when pricing, FX, token bounds, or tariff lock are missing or invalid."""


class MissionBudgetUnreconciledError(MissionBudgetError):
    """Raised when an unverified/in-flight spend hold blocks further dispatch."""


def _dec(value: Any, *, field: str, allow_zero: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise MissionBudgetConfigError(f"{field}: missing or boolean value")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise MissionBudgetConfigError(f"{field}: invalid decimal") from None
    if not d.is_finite():
        raise MissionBudgetConfigError(f"{field}: non-finite decimal")
    if d < 0 or (not allow_zero and d == 0):
        raise MissionBudgetConfigError(f"{field}: must be {'>= 0' if allow_zero else '> 0'}")
    return d


def _ceil_eur(amount: Decimal) -> Decimal:
    return amount.quantize(EUR_QUANT, rounding=ROUND_CEILING)


@dataclass(frozen=True)
class ModelTariff:
    """Explicit verified per-token and fixed pricing for a single route/model."""

    model_id: str
    endpoint: str
    input_usd_per_1m: Decimal
    output_usd_per_1m: Decimal
    reasoning_usd_per_1m: Decimal = Decimal("0")
    tool_usd_per_call: Decimal = Decimal("0")
    embedding_usd_per_1m: Decimal = Decimal("0")
    fixed_request_usd: Decimal = Decimal("0")
    max_input_tokens: int = 8192
    max_output_tokens: int = 1024
    max_reasoning_tokens: int = 1024
    zdr_required: bool = True
    data_region: str = "europe"

    def validate(self) -> None:
        if not self.model_id.strip():
            raise MissionBudgetConfigError("model_id required")
        if self.model_id.strip().endswith(":free"):
            raise MissionBudgetConfigError("free-labeled models are excluded from tariffed Phase B budget")
        if not self.endpoint.startswith("https://eu.openrouter.ai/"):
            raise MissionBudgetConfigError("Phase B tariff endpoint must be EU OpenRouter")
        if not self.zdr_required or self.data_region.strip().lower() != "europe":
            raise MissionBudgetConfigError("Phase B tariff requires ZDR and Europe data_region")
        _dec(self.input_usd_per_1m, field="input_usd_per_1m")
        _dec(self.output_usd_per_1m, field="output_usd_per_1m")
        _dec(self.reasoning_usd_per_1m, field="reasoning_usd_per_1m", allow_zero=True)
        _dec(self.tool_usd_per_call, field="tool_usd_per_call", allow_zero=True)
        _dec(self.embedding_usd_per_1m, field="embedding_usd_per_1m", allow_zero=True)
        _dec(self.fixed_request_usd, field="fixed_request_usd", allow_zero=True)
        for name, val in (
            ("max_input_tokens", self.max_input_tokens),
            ("max_output_tokens", self.max_output_tokens),
            ("max_reasoning_tokens", self.max_reasoning_tokens),
        ):
            if type(val) is not int or val < 0 or (name != "max_reasoning_tokens" and val <= 0):
                raise MissionBudgetConfigError(f"{name}: invalid integer bound")

    def fingerprint(self) -> str:
        payload = {
            "model_id": self.model_id,
            "endpoint": self.endpoint,
            "input_usd_per_1m": str(self.input_usd_per_1m),
            "output_usd_per_1m": str(self.output_usd_per_1m),
            "reasoning_usd_per_1m": str(self.reasoning_usd_per_1m),
            "tool_usd_per_call": str(self.tool_usd_per_call),
            "embedding_usd_per_1m": str(self.embedding_usd_per_1m),
            "fixed_request_usd": str(self.fixed_request_usd),
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "max_reasoning_tokens": self.max_reasoning_tokens,
            "zdr_required": self.zdr_required,
            "data_region": self.data_region,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class MissionBudgetPolicy:
    """All-inclusive EUR mission budget policy."""

    hard_cap_eur: Decimal = ABSOLUTE_HARD_CAP_EUR
    operational_cap_eur: Decimal = DEFAULT_OPERATIONAL_CAP_EUR
    usd_to_eur_conservative: Decimal = Decimal("1.05")
    tax_and_fee_multiplier: Decimal = Decimal("1.25")  # VAT + FX + payment fee margin
    phase_caps_eur: dict[str, Decimal] | None = None
    allow_implicit_retries: bool = False
    allow_fallback_models: bool = False
    block_on_unreconciled_spend: bool = True

    def validate(self) -> None:
        hard = _dec(self.hard_cap_eur, field="hard_cap_eur")
        op = _dec(self.operational_cap_eur, field="operational_cap_eur")
        fx = _dec(self.usd_to_eur_conservative, field="usd_to_eur_conservative")
        mult = _dec(self.tax_and_fee_multiplier, field="tax_and_fee_multiplier")
        if hard > ABSOLUTE_HARD_CAP_EUR:
            raise MissionBudgetConfigError("hard_cap_eur cannot exceed 1.00 EUR")
        if self.block_on_unreconciled_spend is not True:
            raise MissionBudgetConfigError("Unreconciled spend must block dispatch")
        if op > hard:
            raise MissionBudgetConfigError("operational_cap_eur cannot exceed hard_cap_eur")
        if fx < Decimal("0.80"):
            raise MissionBudgetConfigError("usd_to_eur_conservative too low to be prudent")
        if mult < Decimal("1.00"):
            raise MissionBudgetConfigError("tax_and_fee_multiplier must be >= 1.00")
        if self.allow_implicit_retries or self.allow_fallback_models:
            raise MissionBudgetConfigError("Implicit retries and fallback models must remain disabled")
        caps = self.phase_caps_eur or DEFAULT_PHASE_CAPS_EUR
        total_phase_caps = sum((_dec(v, field=f"phase_cap[{k}]") for k, v in caps.items()), Decimal("0"))
        if total_phase_caps > hard:
            raise MissionBudgetConfigError(
                f"Sum of phase caps ({total_phase_caps} EUR) exceeds hard cap ({hard} EUR)"
            )


def compute_max_attempt_eur(
    tariff: ModelTariff,
    policy: MissionBudgetPolicy,
    *,
    input_tokens_bound: int,
    output_tokens_bound: int,
    reasoning_tokens_bound: int = 0,
    tool_calls_bound: int = 0,
    embedding_tokens_bound: int = 0,
) -> Decimal:
    """Compute conservative worst-case all-inclusive EUR cost for one attempt."""
    tariff.validate()
    policy.validate()
    for name, val, limit in (
        ("input_tokens_bound", input_tokens_bound, tariff.max_input_tokens),
        ("output_tokens_bound", output_tokens_bound, tariff.max_output_tokens),
        ("reasoning_tokens_bound", reasoning_tokens_bound, tariff.max_reasoning_tokens),
    ):
        if type(val) is not int or val < 0 or val > limit:
            raise MissionBudgetConfigError(f"{name}={val} outside verified bound 0..{limit}")
    if input_tokens_bound == 0 or output_tokens_bound == 0:
        raise MissionBudgetConfigError("input_tokens_bound and output_tokens_bound must be > 0")
    if type(tool_calls_bound) is not int or tool_calls_bound < 0:
        raise MissionBudgetConfigError("tool_calls_bound must be >= 0")
    if type(embedding_tokens_bound) is not int or embedding_tokens_bound < 0:
        raise MissionBudgetConfigError("embedding_tokens_bound must be >= 0")

    million = Decimal("1000000")
    usd_total = (
        (Decimal(input_tokens_bound) * tariff.input_usd_per_1m) / million
        + (Decimal(output_tokens_bound) * tariff.output_usd_per_1m) / million
        + (Decimal(reasoning_tokens_bound) * tariff.reasoning_usd_per_1m) / million
        + (Decimal(tool_calls_bound) * tariff.tool_usd_per_call)
        + (Decimal(embedding_tokens_bound) * tariff.embedding_usd_per_1m) / million
        + tariff.fixed_request_usd
    )
    eur_all_in = usd_total * policy.usd_to_eur_conservative * policy.tax_and_fee_multiplier
    return _ceil_eur(eur_all_in)


def usd_receipt_to_all_in_eur(actual_usd: Decimal, policy: MissionBudgetPolicy) -> Decimal:
    """Convert an authoritative USD provider receipt to all-inclusive EUR (rounded up)."""
    usd = _dec(actual_usd, field="actual_usd", allow_zero=True)
    policy.validate()
    return _ceil_eur(usd * policy.usd_to_eur_conservative * policy.tax_and_fee_multiplier)


_PROCESS_LOCK = threading.Lock()


class PersistentMissionBudget:
    """File-backed atomic EUR budget ledger surviving restarts, crashes, and concurrency."""

    def __init__(self, state_path: str | Path, policy: MissionBudgetPolicy | None = None):
        self.state_path = Path(state_path)
        self.lock_path = self.state_path.with_suffix(self.state_path.suffix + ".lock")
        self.policy = policy or MissionBudgetPolicy()
        self.policy.validate()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _locked_state(self):
        with _PROCESS_LOCK:
            deadline = time.monotonic() + 10.0
            fd = None
            while True:
                try:
                    fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                    break
                except FileExistsError:
                    if time.monotonic() > deadline:
                        raise MissionBudgetError("Timed out acquiring mission budget lock")
                    time.sleep(0.01)
            try:
                state = self._read_state_unlocked()
                yield state
                self._write_state_unlocked(state)
            finally:
                if fd is not None:
                    os.close(fd)
                try:
                    self.lock_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _default_state(self) -> dict[str, Any]:
        caps = self.policy.phase_caps_eur or DEFAULT_PHASE_CAPS_EUR
        return {
            "version": 2,
            "usd_to_eur": str(self.policy.usd_to_eur_conservative),
            "fee_multiplier": str(self.policy.tax_and_fee_multiplier),
            "hard_cap_eur": str(self.policy.hard_cap_eur),
            "operational_cap_eur": str(self.policy.operational_cap_eur),
            "phase_caps_eur": {k: str(v) for k, v in caps.items()},
            "tariff_snapshots": {},
            "attempts": {},
        }

    def _read_state_unlocked(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._default_state()
        raw = self.state_path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise MissionBudgetError(f"Corrupted mission budget ledger: {exc}") from None
        expected = self._default_state()
        if not isinstance(data, dict) or any(
            data.get(key) != value for key, value in expected.items()
            if key not in {"attempts", "tariff_snapshots"}
        ):
            raise MissionBudgetError("Incompatible mission budget ledger schema")
        return data

    def _write_state_unlocked(self, state: dict[str, Any]) -> None:
        tmp = self.state_path.with_suffix(f".tmp.{uuid.uuid4().hex}")
        with tmp.open("x", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.state_path)

    def _totals(self, state: dict[str, Any]) -> tuple[Decimal, Decimal, dict[str, Decimal], list[str]]:
        settled = Decimal("0")
        held = Decimal("0")
        per_phase: dict[str, Decimal] = {}
        unreconciled: list[str] = []
        for aid, rec in state["attempts"].items():
            phase = rec["phase"]
            status = rec["status"]
            if status == "reconciled":
                amt = _dec(rec["settled_eur"], field=f"attempt[{aid}].settled_eur", allow_zero=True)
                settled += amt
                per_phase[phase] = per_phase.get(phase, Decimal("0")) + amt
            elif status == "released_not_sent":
                continue
            else:
                if status == "reviewed_rejection":
                    # Mission-only review of a retired, single-use synthetic key.
                    # Never create a generation receipt or release its original hold.
                    review = rec.get("rejection_review")
                    if (not isinstance(review, dict) or review.get("attempt") != aid
                            or review.get("http") != 400 or rec.get("actual_usd") is not None
                            or rec.get("generation_id") is not None
                            or rec.get("settled_eur") is not None
                            or not isinstance(review.get("evidence_sha256"), str)
                            or not isinstance(review.get("evidence"), dict)
                            or review["evidence_sha256"] != hashlib.sha256(
                                json.dumps(review["evidence"], sort_keys=True).encode()
                            ).hexdigest()
                            or rec.get("error") != "HTTP400_generation_404"
                            or _dec(rec["reserved_eur"], field="rejection hold") <= 0):
                        raise MissionBudgetError("Invalid rejection review")
                elif status not in {"reserved", "dispatching", "uncertain_after_crash", "receipt_conflict"}:
                    raise MissionBudgetError("Unknown attempt state")
                amt = _dec(rec["reserved_eur"], field=f"attempt[{aid}].reserved_eur", allow_zero=True)
                held += amt
                per_phase[phase] = per_phase.get(phase, Decimal("0")) + amt
                if status in {"uncertain_after_crash", "receipt_conflict", "dispatching"}:
                    unreconciled.append(aid)
        return settled, held, per_phase, unreconciled

    def snapshot(self) -> dict[str, Any]:
        with self._locked_state() as state:
            settled, held, per_phase, unreconciled = self._totals(state)
            committed = settled + held
            return {
                "hard_cap_eur": str(self.policy.hard_cap_eur),
                "operational_cap_eur": str(self.policy.operational_cap_eur),
                "settled_eur": str(settled),
                "held_eur": str(held),
                "committed_eur": str(committed),
                "remaining_operational_eur": str(max(Decimal("0"), self.policy.operational_cap_eur - committed)),
                "remaining_hard_eur": str(max(Decimal("0"), self.policy.hard_cap_eur - committed)),
                "per_phase_eur": {k: str(v) for k, v in per_phase.items()},
                "unreconciled_attempts": unreconciled,
                "total_attempts": len(state["attempts"]),
            }

    def reserve_attempt(
        self,
        *,
        attempt_id: str,
        phase: str,
        case_id: str,
        turn_index: int,
        tariff: ModelTariff,
        input_tokens_bound: int,
        output_tokens_bound: int,
        reasoning_tokens_bound: int = 0,
        tool_calls_bound: int = 0,
        embedding_tokens_bound: int = 0,
    ) -> dict[str, Any]:
        """Atomically verify tariff lock, unreconciled state, phase cap, and global cap before network."""
        if not attempt_id.strip():
            raise MissionBudgetConfigError("attempt_id required")
        max_eur = compute_max_attempt_eur(
            tariff,
            self.policy,
            input_tokens_bound=input_tokens_bound,
            output_tokens_bound=output_tokens_bound,
            reasoning_tokens_bound=reasoning_tokens_bound,
            tool_calls_bound=tool_calls_bound,
            embedding_tokens_bound=embedding_tokens_bound,
        )
        tariff_fp = tariff.fingerprint()

        with self._locked_state() as state:
            if attempt_id in state["attempts"]:
                raise MissionBudgetError(f"Duplicate attempt_id refused: {attempt_id}")

            phase_caps = state["phase_caps_eur"]
            if phase not in phase_caps:
                raise MissionBudgetConfigError(f"Unknown Phase B block/phase: {phase}")
            phase_cap = _dec(phase_caps[phase], field=f"phase_cap[{phase}]")

            calls = sum(
                1 for row in state["attempts"].values()
                if row["phase"] == phase and row["status"] != "released_not_sent"
                and (phase == "independent_final" or row["model_id"] == tariff.model_id)
            )
            if calls >= PHASE_CALL_LIMITS.get(phase, 0):
                raise MissionBudgetExceeded(f"Phase '{phase}' request limit reached")
            prev_fp = state["tariff_snapshots"].get(tariff.model_id)
            if prev_fp is not None and prev_fp != tariff_fp:
                raise MissionBudgetConfigError(
                    f"Tariff drift detected for model {tariff.model_id}: refusing dispatch"
                )

            settled, held, per_phase, unreconciled = self._totals(state)
            if self.policy.block_on_unreconciled_spend and unreconciled:
                raise MissionBudgetUnreconciledError(
                    f"Unreconciled attempts block new dispatch: {unreconciled}"
                )

            phase_used = per_phase.get(phase, Decimal("0"))
            if phase_used + max_eur > phase_cap:
                raise MissionBudgetExceeded(
                    f"Phase '{phase}' cap exceeded: used={phase_used} + req={max_eur} > cap={phase_cap} EUR"
                )

            committed = settled + held
            if committed + max_eur > self.policy.operational_cap_eur:
                raise MissionBudgetExceeded(
                    f"Operational mission cap exceeded: committed={committed} + req={max_eur} > "
                    f"op_cap={self.policy.operational_cap_eur} EUR"
                )
            if committed + max_eur > self.policy.hard_cap_eur:
                raise MissionBudgetExceeded(
                    f"Absolute hard cap exceeded: committed={committed} + req={max_eur} > "
                    f"hard_cap={self.policy.hard_cap_eur} EUR"
                )

            state["tariff_snapshots"][tariff.model_id] = tariff_fp
            record = {
                "attempt_id": attempt_id,
                "phase": phase,
                "case_id": case_id,
                "turn_index": turn_index,
                "model_id": tariff.model_id,
                "endpoint": tariff.endpoint,
                "tariff_sha256": tariff_fp,
                "reserved_eur": str(max_eur),
                "settled_eur": None,
                "actual_usd": None,
                "status": "reserved",
                "generation_id": None,
                "error": None,
            }
            state["attempts"][attempt_id] = record
            return dict(record)

    def mark_dispatching(self, attempt_id: str) -> None:
        """Persist dispatching marker BEFORE opening network socket so crash stays held."""
        with self._locked_state() as state:
            rec = state["attempts"].get(attempt_id)
            if rec is None or rec["status"] != "reserved":
                raise MissionBudgetError(f"Attempt {attempt_id} cannot transition to dispatching")
            if self._totals(state)[3]:
                raise MissionBudgetUnreconciledError("Unreconciled attempt before dispatch")
            rec["status"] = "dispatching"

    def mark_not_sent(self, attempt_id: str, reason: str = "halted_before_network") -> None:
        """Release reservation ONLY when provably halted before any network attempt."""
        with self._locked_state() as state:
            rec = state["attempts"].get(attempt_id)
            if rec is None:
                raise MissionBudgetError(f"Unknown attempt {attempt_id}")
            if rec["status"] != "reserved":
                raise MissionBudgetError(
                    f"Cannot release attempt {attempt_id} in status={rec['status']}; network may have occurred"
                )
            rec["status"] = "released_not_sent"
            rec["error"] = reason

    def record_reviewed_rejection(self, attempt_id: str, *, evidence: dict) -> None:
        """Operator-reviewed mission accounting only, never provider settlement.

        Require independent final account evidence for an expired dedicated
        key. HTTP status or an absent generation alone is never sufficient.
        The rejected request still counts against all limits, in full.
        """
        required = {
            "attempt": attempt_id, "http": 400, "upstream_status": 400,
            "upstream_attempts": 1, "key_expired": True, "key_disabled": True,
            "exclusive_key": True, "generation_transactions": 0,
            "usage_usd": "0", "byok_usd": "0", "auxiliary_services": False,
        }
        if (type(evidence) is not dict or any(type(evidence.get(k)) is not type(v)
                or evidence[k] != v for k, v in required.items())
                or not all(isinstance(evidence.get(k), str) and evidence[k].strip()
                           for k in ("key_name", "reviewed_at", "upstream_id", "source"))):
            raise MissionBudgetError("Incomplete rejection evidence")
        digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
        review = dict(attempt=attempt_id, http=400, evidence=evidence, evidence_sha256=digest)
        with self._locked_state() as state:
            rec = state["attempts"].get(attempt_id)
            if rec and rec.get("status") == "reviewed_rejection" and rec.get("rejection_review") == review:
                return
            if (not rec or len(state["attempts"]) != 1
                    or rec["status"] != "uncertain_after_crash" or rec["phase"] != "smoke"
                    or rec["error"] != "HTTP400_generation_404"
                    or evidence.get("model") != rec["model_id"]
                    or evidence.get("case") != rec["case_id"]):
                raise MissionBudgetError("Ineligible rejection")
            rec.update(status="reviewed_rejection", rejection_review=review)
            self._totals(state)

    def mark_uncertain(self, attempt_id: str, reason: str = "network_timeout_or_crash") -> None:
        """Keep full reservation locked after uncertain network outcome or crash."""
        with self._locked_state() as state:
            rec = state["attempts"].get(attempt_id)
            if rec is None:
                raise MissionBudgetError(f"Unknown attempt {attempt_id}")
            if rec["status"] not in {"dispatching", "uncertain_after_crash"}:
                raise MissionBudgetError(f"Unexpected transition to uncertain from {rec['status']}")
            rec["status"] = "uncertain_after_crash"
            rec["error"] = reason

    def reconcile_receipt(
        self,
        attempt_id: str,
        *,
        generation_id: str,
        actual_usd: Decimal,
        model_id: str,
    ) -> dict[str, Any]:
        """Idempotently settle an attempt from an authoritative provider receipt."""
        if not generation_id.strip():
            raise MissionBudgetError("generation_id required for reconciliation")
        settled_eur = usd_receipt_to_all_in_eur(actual_usd, self.policy)

        with self._locked_state() as state:
            rec = state["attempts"].get(attempt_id)
            if rec is None:
                raise MissionBudgetError(f"Unknown attempt {attempt_id}")
            if rec["status"] not in {"dispatching", "uncertain_after_crash", "reconciled"}:
                raise MissionBudgetError(f"Cannot reconcile attempt in status={rec['status']}")
            if any(aid != attempt_id and row["generation_id"] == generation_id
                   for aid, row in state["attempts"].items()):
                rec["status"] = "receipt_conflict"
                rec["error"] = "reused_generation_id"
                self._write_state_unlocked(state)
                raise MissionBudgetError("Generation ID already used")
            if rec["model_id"] != model_id:
                rec["status"] = "receipt_conflict"
                rec["error"] = f"model_mismatch:{model_id}"
                self._write_state_unlocked(state)
                raise MissionBudgetError(f"Receipt model mismatch for {attempt_id}")
            if rec["status"] == "reconciled":
                if rec["generation_id"] == generation_id and Decimal(rec["actual_usd"]) == actual_usd:
                    return dict(rec)
                rec["status"] = "receipt_conflict"
                rec["error"] = "duplicate_receipt_conflict"
                rec["reserved_eur"] = str(max(Decimal(rec["reserved_eur"]), settled_eur))
                self._write_state_unlocked(state)
                raise MissionBudgetError(f"Conflicting duplicate receipt for {attempt_id}")
            if rec["status"] not in {"dispatching", "uncertain_after_crash"}:
                raise MissionBudgetError(f"Cannot reconcile attempt in status={rec['status']}")

            reserved_eur = _dec(rec["reserved_eur"], field="reserved_eur")
            if settled_eur > reserved_eur:
                # Never release hold or under-account when actual exceeds reservation!
                rec["reserved_eur"] = str(settled_eur)
                rec["actual_usd"] = str(_dec(actual_usd, field="actual_usd", allow_zero=True))
                rec["generation_id"] = generation_id
                rec["status"] = "receipt_conflict"
                rec["error"] = f"receipt_exceeded_reserve:{settled_eur}>{reserved_eur}"
                self._write_state_unlocked(state)
                raise MissionBudgetExceeded(
                    f"Receipt {settled_eur} EUR exceeded reservation {reserved_eur} EUR; hold locked"
                )

            rec["generation_id"] = generation_id
            rec["actual_usd"] = str(_dec(actual_usd, field="actual_usd", allow_zero=True))
            rec["settled_eur"] = str(settled_eur)
            rec["status"] = "reconciled"
            rec["error"] = None
            return dict(rec)
