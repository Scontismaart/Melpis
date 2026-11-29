from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from src.core.gdpr.webhook_replay_proof import overdue_webhook_replay_proofs
from src.whatsapp.idempotency import dedup_check
from tests.core.gdpr.test_webhook_replay_proof import (
    conclude_synthetic_receipt,
    create_worker,
    current_disposition,
)


pytestmark = pytest.mark.asyncio

_RENEW = "SELECT public.renew_webhook_replay_proof($1,$2,$3,$4,$5,$6,$7)"


async def test_webhook_replay_renewal_requires_exact_prior_tuple_and_current_approval(pg_pool):
    external_id = "synthetic-webhook-renewal"
    org, worker = await create_worker(pg_pool)
    digest = await conclude_synthetic_receipt(pg_pool, org, worker, external_id)
    old = await current_disposition(pg_pool, org, digest)
    prior_deadline = datetime.fromisoformat(old["review_at"])
    prior_approval = old["approval_sha256"]
    deadline = prior_deadline + timedelta(hours=4)
    reference = "qa:exact-webhook-renewal"
    approval = sha256(reference.encode()).hexdigest()

    await pg_pool.execute("""UPDATE webhook_idempotency
        SET created_at=statement_timestamp()-interval '92 days',
            concluded_at=statement_timestamp()-interval '91 days'
        WHERE organization_id=$1 AND receipt_key_sha256=$2""", org, digest)
    assert not await pg_pool.fetchval(_RENEW, org, digest, prior_deadline, prior_approval, deadline, approval, False)
    assert await pg_pool.fetchval(
        "SELECT public.apply_webhook_replay_proof($1,$2,$3,$4,false)", org, digest, prior_deadline, prior_approval)
    assert not await pg_pool.fetchval(_RENEW, org, digest, prior_deadline, prior_approval, deadline, approval, False)
    assert not await pg_pool.fetchval(_RENEW, org, digest, prior_deadline, prior_approval, deadline, approval, True)

    async with pg_pool.acquire() as conn, conn.transaction():
        elapsed = conn.transaction()
        await elapsed.start()
        try:
            # Represent the same committed proof after its finite deadline.
            await conn.execute("""UPDATE public.webhook_idempotency
                SET replay_review_at=statement_timestamp()-interval '1 second'
                WHERE organization_id=$1 AND receipt_key_sha256=$2""", org, digest)
            assert await overdue_webhook_replay_proofs(conn, org) == 1
            assert not await dedup_check(conn, external_id, "status", "delivered")
        finally:
            await elapsed.rollback()

    await pg_pool.execute("""INSERT INTO gdpr_policies(organization_id,category,version,erasure_allowed,
        retention_days,legal_hold,approval_reference,approved_by,approved_at,valid_until)
        VALUES($1,'security_evidence','v2',false,NULL,false,$2,'qa',clock_timestamp(),$3)""",
        org, reference, deadline)
    assert not await pg_pool.fetchval(_RENEW, uuid4(), digest, prior_deadline, prior_approval, deadline, approval, False)
    assert not await pg_pool.fetchval(_RENEW, org, digest, prior_deadline, "0" * 64, deadline, approval, False)
    assert not await pg_pool.fetchval(_RENEW, org, digest, prior_deadline, prior_approval, prior_deadline, approval, False)
    assert not await pg_pool.fetchval(_RENEW, org, digest, prior_deadline, prior_approval, deadline, prior_approval, False)

    async with pg_pool.acquire() as conn, conn.transaction():
        savepoint = conn.transaction()
        await savepoint.start()
        await conn.execute("""INSERT INTO gdpr_retention_holds(organization_id,hold_id,category,scope,
            reason_code,authority_reference,approved_by,approved_at,review_by)
            VALUES($1,$2,'security_evidence','organization','litigation','qa:hold','qa',
                   clock_timestamp(),clock_timestamp()+interval '1 day')""", org, uuid4())
        assert not await conn.fetchval(_RENEW, org, digest, prior_deadline, prior_approval, deadline, approval, False)
        await savepoint.rollback()
        assert await conn.fetchval(_RENEW, org, digest, prior_deadline, prior_approval, deadline, approval, False)
        assert not await conn.fetchval(_RENEW, org, digest, prior_deadline, prior_approval, deadline, approval, False)

    proof = await pg_pool.fetchrow("""SELECT created_at,concluded_at,replay_review_at,replay_approval_sha256
        FROM webhook_idempotency WHERE organization_id=$1 AND receipt_key_sha256=$2""", org, digest)
    assert dict(proof) == {"created_at": None, "concluded_at": None,
                           "replay_review_at": deadline, "replay_approval_sha256": approval}
    assert not await dedup_check(pg_pool, external_id, "status", "delivered")
    for role in ("anon", "authenticated", "service_role", "melpis_c24_retention", "melpis_c24_booking_worker"):
        assert not await pg_pool.fetchval("""SELECT has_function_privilege($1,
            'public.renew_webhook_replay_proof(uuid,bytea,timestamptz,text,timestamptz,text,boolean)','EXECUTE')""", role)
