"""Unit tests for fail-closed paid period expiration in check_feature_blocked_by_plan."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from src.api.routes.common import check_feature_blocked_by_plan


def _repo_with_billing(snapshot: dict):
    class FakeRepo:
        get_organization_billing = AsyncMock(return_value=snapshot)

    return FakeRepo()


@pytest.mark.asyncio
async def test_active_subscription_with_expired_period_blocks_paid_features():
    repo = _repo_with_billing({
        "plan": "pro",
        "subscription_status": "active",
        "trial_end": None,
        "current_period_end": datetime.now(timezone.utc) - timedelta(minutes=5),
        "ai_accounting_blocked": False,
    })
    reason = await check_feature_blocked_by_plan(repo, "org-1", "rag")
    assert reason is not None
    assert "scaduto" in reason.lower()


@pytest.mark.asyncio
async def test_active_subscription_with_naive_or_null_period_end_fails_closed():
    repo_null = _repo_with_billing({
        "plan": "pro",
        "subscription_status": "active",
        "trial_end": None,
        "current_period_end": None,
        "ai_accounting_blocked": False,
    })
    assert await check_feature_blocked_by_plan(repo_null, "org-1", "rag") is not None

    repo_naive = _repo_with_billing({
        "plan": "pro",
        "subscription_status": "active",
        "trial_end": None,
        "current_period_end": datetime.now() + timedelta(days=10),
        "ai_accounting_blocked": False,
    })
    assert await check_feature_blocked_by_plan(repo_naive, "org-1", "rag") is not None


@pytest.mark.asyncio
async def test_active_subscription_with_future_period_end_allows_plan_features():
    repo = _repo_with_billing({
        "plan": "pro",
        "subscription_status": "active",
        "trial_end": None,
        "current_period_end": datetime.now(timezone.utc) + timedelta(days=15),
        "ai_accounting_blocked": False,
    })
    assert await check_feature_blocked_by_plan(repo, "org-1", "rag") is None
    assert await check_feature_blocked_by_plan(repo, "org-1", "recensioni") is None
