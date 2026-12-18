"""Phase B transport boundary. No credentials, default transport or live switch.

The isolated evaluator must supply the same persistent budget for the entire
mission. Only the application's verified PostgreSQL receipt can settle a hold.
"""
from __future__ import annotations

import json
from decimal import Decimal
from uuid import UUID

from eval.ai_reliability.phase_b.mission_budget import (
    MissionBudgetError, ModelTariff, PersistentMissionBudget,
)
from src.core.commercial_ai_profile import (
    COMMERCIAL_GATEWAY, CommercialOpenRouterConfig, compute_commercial_input_bound,
)


class AppTurnBudget:
    """One explicit, text-only GPT-OSS dispatch on an isolated synthetic turn."""

    def __init__(self, budget: PersistentMissionBudget, config: CommercialOpenRouterConfig,
                 *, phase: str, case_id: str, turn: int):
        if (config.model not in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}
                or config.gateway != COMMERCIAL_GATEWAY or config.upstream != "amazon-bedrock/eu-west-1"
                or not config.reasoning_required or not case_id or turn < 0):
            raise MissionBudgetError("Unapproved Phase B route or turn")
        self.config = config
        self.budget = budget
        self.phase, self.case_id, self.turn = phase, case_id, turn
        self.attempt = None

    def before_send(self, request) -> UUID:
        """Call inside the intercepted HTTP transport before any bytes leave."""
        cfg = self.config
        target = COMMERCIAL_GATEWAY + "/chat/completions"
        body = json.loads(request.content)
        if (self.attempt is not None or request.method != "POST" or str(request.url) != target
                or body.get("model") != cfg.model or body.get("provider") != cfg.provider_options()
                or body.get("service_tier") != "default" or body.get("stream") is not False
                or set(body) - {"model", "provider", "service_tier", "stream", "user", "messages",
                                "temperature", "max_tokens", "stop", "response_format"}
                or type(body.get("max_tokens")) is not int
                or not 0 < body["max_tokens"] <= cfg.max_completion_tokens
                or compute_commercial_input_bound(body["messages"]) > cfg.max_prompt_tokens):
            raise MissionBudgetError("Unapproved Phase B request")
        attempt = UUID(body["user"])
        if not attempt.int or str(attempt) != body['user']:
            raise MissionBudgetError("Invalid dispatch ID")
        # Use the configured maximum, even for shorter prompts. This route's
        # completion limit includes reasoning and bills it at the output rate.
        tariff = ModelTariff(
            model_id=cfg.model, endpoint=target,
            input_usd_per_1m=cfg.prompt_price_usd * 1_000_000,
            output_usd_per_1m=cfg.completion_price_usd * 1_000_000,
            fixed_request_usd=cfg.request_price_usd,
            max_input_tokens=cfg.max_prompt_tokens, max_output_tokens=cfg.max_completion_tokens,
        )
        self.budget.reserve_attempt(
            attempt_id=str(attempt), phase=self.phase, case_id=self.case_id,
            turn_index=self.turn, tariff=tariff,
            input_tokens_bound=cfg.max_prompt_tokens, output_tokens_bound=cfg.max_completion_tokens,
        )
        self.attempt = attempt
        self.budget.mark_dispatching(str(attempt))
        return attempt

    async def settle(self, pool, organization_id: UUID):
        if self.attempt is None:
            raise MissionBudgetError("No matching Phase B dispatch")
        rows = await pool.fetch(
            """SELECT e.details FROM provider_attempt_evidence e
               JOIN provider_attempt_runtime r
                 ON r.organization_id=e.organization_id AND r.attempt_id=e.attempt_id
                AND r.lease_epoch=e.lease_epoch AND r.generation_id=e.details->>'generation_id'
              WHERE e.organization_id=$1 AND e.attempt_id=$2 AND r.dispatch_state='verified'
                AND e.event_type='openrouter_generation_verified'
                AND EXISTS (SELECT 1 FROM provider_attempt_evidence a
                            WHERE a.organization_id=e.organization_id AND a.attempt_id=e.attempt_id
                              AND a.lease_epoch=e.lease_epoch AND a.worker_id=e.worker_id
                              AND a.event_type='attempt_reconciled'
                              AND a.details->>'source'='openrouter_generation_api')""",
            organization_id, self.attempt,
        )
        if len(rows) != 1:
            raise MissionBudgetError("Missing or ambiguous verified receipt")
        data = rows[0]["details"]
        if isinstance(data, str):
            data = json.loads(data)
        if (data["gateway"] != self.config.gateway or data["upstream"] != self.config.upstream
                or data["model"] != self.config.model or data["cost_currency"] != "USD"
                or not Decimal(data["provider_cost_usd"]) > 0):
            raise MissionBudgetError("Receipt inconsistent with Phase B dispatch")
        return self.budget.reconcile_receipt(
            str(self.attempt), generation_id=data["generation_id"],
            actual_usd=Decimal(data["provider_cost_usd"]), model_id=data["model"],
        )
