"""Unit tests for fail-closed AI blocking vs manual dashboard preservation on expired paid periods."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from src.api.routes.common import check_feature_blocked_by_plan
from src.core.billing.suspension import AIGenerationBlocked, assert_ai_generation_allowed


def _repo_with_billing(snapshot: dict):
    class FakeRepo:
        get_organization_billing = AsyncMock(return_value=snapshot)

    return FakeRepo()


def test_ai_generation_fails_closed_on_expired_naive_or_null_period_end():
    base = {
        "plan": "pro",
        "subscription_status": "active",
        "trial_end": None,
        "messages_limit": 500,
        "messages_used_this_period": 10,
        "ai_accounting_blocked": False,
    }
    for bad_end in (
        datetime.now(timezone.utc) - timedelta(minutes=5),
        None,
        datetime.now() + timedelta(days=10),
    ):
        with pytest.raises(AIGenerationBlocked, match="paid period unavailable or expired"):
            assert_ai_generation_allowed({**base, "current_period_end": bad_end})

    # Valid future UTC period authorizes AI generation
    assert_ai_generation_allowed({
        **base,
        "current_period_end": datetime.now(timezone.utc) + timedelta(days=15),
    })


@pytest.mark.asyncio
async def test_feature_gating_preserves_manual_dashboard_ops_during_pending_renewal_and_blocks_canceled():
    expired_active_repo = _repo_with_billing({
        "plan": "pro",
        "subscription_status": "active",
        "trial_end": None,
        "current_period_end": datetime.now(timezone.utc) - timedelta(minutes=5),
        "ai_accounting_blocked": False,
    })
    # Manual dashboard routes (list/approve reviews, manage docs) remain accessible
    # while AI generations are hard-blocked by assert_ai_generation_allowed().
    assert await check_feature_blocked_by_plan(expired_active_repo, "org-1", "rag") is None
    assert await check_feature_blocked_by_plan(expired_active_repo, "org-1", "recensioni") is None

    canceled_repo = _repo_with_billing({
        "plan": "pro",
        "subscription_status": "canceled",
        "trial_end": None,
        "current_period_end": datetime.now(timezone.utc) - timedelta(minutes=5),
        "ai_accounting_blocked": False,
    })
    assert await check_feature_blocked_by_plan(canceled_repo, "org-1", "rag") is not None
    assert await check_feature_blocked_by_plan(canceled_repo, "org-1", "recensioni") is not None
