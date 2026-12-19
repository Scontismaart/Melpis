"""Activity 4 — Integrated offline PostgreSQL verification for #101 Stripe & subscriptions.

Complements PR #280's `test_webhook_ordering.py` and `test_signed_webhook_entitlement.py`
by verifying the 3-plan matrix (Essenziale 500, Crescita 2000, Scala 10000), expired period
AI blocking with manual dashboard preservation, and quota admission boundary on real PG17.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src.api.routes.common import check_feature_blocked_by_plan
from src.core.billing import plans
from src.core.billing.quota_reservations import QuotaConflict, QuotaOperation, QuotaReservations
from src.core.billing.suspension import AIGenerationBlocked, assert_ai_generation_allowed
from src.whatsapp.repository import Repository


pytestmark = pytest.mark.asyncio


async def test_expired_paid_period_blocks_ai_and_quota_while_preserving_manual_dashboard(pg_pool, sample_org):
    repo = Repository(pg_pool)
    org_id = sample_org["id"]
    now = datetime.now(timezone.utc)
    sub_id = f"sub_Stripe101{uuid.uuid4().hex[:8]}"

    # 1. Active within paid period -> AI allowed, RAG allowed
    await pg_pool.execute(
        """UPDATE organizations
              SET plan='starter', subscription_status='active', subscription_id=$2,
                  stripe_customer_id=$3, messages_limit=500, messages_used_this_period=120,
                  current_period_start=$4, current_period_end=$5
            WHERE id=$1""",
        org_id, sub_id, f"cus_{sub_id[-6:]}", now - timedelta(days=20), now + timedelta(days=10),
    )
    billing_active = await repo.billing_repo.get_organization_billing(org_id)
    assert_ai_generation_allowed(billing_active)
    assert await check_feature_blocked_by_plan(repo.billing_repo, org_id, "rag") is None

    # 2. Past current_period_end -> AI & quota admission fail-closed, manual dashboard stays open
    await pg_pool.execute(
        "UPDATE organizations SET current_period_end=$2 WHERE id=$1",
        org_id, now - timedelta(minutes=5),
    )
    billing_expired = await repo.billing_repo.get_organization_billing(org_id)
    with pytest.raises(AIGenerationBlocked, match="expired"):
        assert_ai_generation_allowed(billing_expired)

    qr = QuotaReservations(pg_pool)
    op = QuotaOperation(
        organization_id=org_id,
        source_id=uuid.uuid4(),
        channel="inbound",
        payload_hash=hashlib.sha256(b"expired-period-101").hexdigest(),
    )
    with pytest.raises(QuotaConflict):
        await qr.reserve(op)

    # Dashboard/manual feature management stays accessible during expired renewal period,
    # while AI generation (assert_ai_generation_allowed + QuotaReservations) is strictly blocked;
    # full cancellation ('canceled') blocks paid features too.
    assert await check_feature_blocked_by_plan(repo.billing_repo, org_id, "rag") is None
    await pg_pool.execute("UPDATE organizations SET subscription_status='canceled' WHERE id=$1", org_id)
    assert await check_feature_blocked_by_plan(repo.billing_repo, org_id, "rag") is not None

    # 3. Verify quota boundary on all 3 plans (Essenziale 500, Crescita 2000, Scala 10000)
    contact_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    await pg_pool.execute(
        "INSERT INTO contacts (id, organization_id, phone_number) VALUES ($1, $2, '+393407770001')",
        contact_id, org_id,
    )
    await pg_pool.execute(
        "INSERT INTO conversations (id, organization_id, contact_id) VALUES ($1, $2, $3)",
        conv_id, org_id, contact_id,
    )
    for slug, limit in (("starter", 500), ("pro", 2000), ("business", 10000)):
        await pg_pool.execute(
            """UPDATE organizations
                  SET plan=$2, subscription_status='active', messages_limit=$3,
                      messages_used_this_period=$3,
                      current_period_start=$4, current_period_end=$5
                WHERE id=$1""",
            org_id, slug, limit, now - timedelta(days=1), now + timedelta(days=29),
        )
        msg_id = uuid.uuid4()
        await pg_pool.execute(
            """INSERT INTO messages (id, organization_id, conversation_id, direction, message_type, content, content_text, status, processing_at)
               VALUES ($1, $2, $3, 'inbound', 'text', '{"text":"quota check"}'::jsonb, 'quota check', 'processing', now())""",
            msg_id, org_id, conv_id,
        )
        res = await qr.reserve(
            QuotaOperation(
                organization_id=org_id,
                source_id=msg_id,
                channel="inbound",
                payload_hash=hashlib.sha256(f"boundary-{slug}".encode()).hexdigest(),
            )
        )
        assert res["status"] == "quota_exceeded", f"Plan {slug} at {limit}/{limit} must return quota_exceeded"


async def test_three_commercial_plan_definitions_unchanged():
    assert plans.PLANS["starter"].name == "Essenziale"
    assert plans.PLANS["starter"].messages_limit == 500
    assert plans.PLANS["starter"].price_monthly_eur == 29
    assert plans.PLANS["pro"].name == "Crescita"
    assert plans.PLANS["pro"].messages_limit == 2000
    assert plans.PLANS["pro"].price_monthly_eur == 69
    assert plans.PLANS["business"].name == "Scala"
    assert plans.PLANS["business"].messages_limit == 10000
    assert plans.PLANS["business"].price_monthly_eur == 149
    assert plans.TRIAL_DAYS == 7
    assert plans.TRIAL_MESSAGES_LIMIT == 150
