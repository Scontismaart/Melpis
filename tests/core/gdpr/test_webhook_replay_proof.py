from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest

from src.core.gdpr.restore_checkpoint import RestoreBlocked
from src.core.gdpr.webhook_replay_proof import capture_webhook_replay_proofs
from src.core.workers.webhook_inbox_worker import WebhookInboxWorker
from src.whatsapp.idempotency import dedup_check
from src.whatsapp.repository import Repository


pytestmark = pytest.mark.asyncio


def delivery(*external_ids):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"statuses": [
        {"id": key, "timestamp": str(int(datetime.now(timezone.utc).timestamp())), "status": "delivered"} for key in external_ids
    ]}}]}]}


async def create_worker(pool):
    org = uuid4()
    await pool.execute("INSERT INTO organizations(id,name) VALUES($1,'Synthetic webhook')", org)
    return org, WebhookInboxWorker(Repository(pool))


async def current_disposition(pool, org, digest):
    deadline = datetime.now(timezone.utc) + timedelta(hours=4)
    approval = "qa:exact-synthetic-webhook-replay"
    await pool.execute("""INSERT INTO gdpr_policies(organization_id,category,version,erasure_allowed,
        retention_days,legal_hold,approval_reference,approved_by,approved_at,valid_until)
        VALUES($1,'technical_receipts','v1',true,90,false,'qa:ordinary','qa',
                  clock_timestamp()-interval '10 days',$2),
              ($1,'security_evidence','v1',false,NULL,false,$3,'qa',clock_timestamp(),$2)""",
        org, deadline, approval)
    return {"receipt_key_sha256": digest.hex(), "review_at": deadline.isoformat(),
            "approval_sha256": sha256(approval.encode()).hexdigest()}


async def receipt_digest(pool, external_id):
    return await pool.fetchval(
        "SELECT public.webhook_receipt_key_sha256($1,'status','delivered')", external_id)


async def conclude_synthetic_receipt(pool, org, worker, external_id):
    await worker.inbox.enqueue(org, "whatsapp", delivery(external_id), "synthetic-qa")
    assert await worker.process_next_batch() == 1
    return await receipt_digest(pool, external_id)


async def test_global_conclusion_uses_only_successful_same_transaction_inserts(pg_pool, monkeypatch):
    org, worker = await create_worker(pg_pool)
    old, new, failed = "synthetic-legacy-key", "synthetic-new-key", "synthetic-rolled-back-key"
    assert await dedup_check(pg_pool, old, "status", "delivered")
    await worker.inbox.enqueue(org, "whatsapp", delivery(old, new), "synthetic-mixed")
    assert await worker.process_next_batch() == 1
    receipt = """SELECT organization_id,concluded_at FROM public.webhook_idempotency
                 WHERE receipt_key_sha256=public.webhook_receipt_key_sha256($1,'status','delivered')"""
    assert dict(await pg_pool.fetchrow(receipt, old)) == {"organization_id": None, "concluded_at": None}
    assert dict(await pg_pool.fetchrow(receipt, new)) == {
        "organization_id": org,
        "concluded_at": await pg_pool.fetchval("SELECT completed_at FROM meta_webhook_inbox WHERE organization_id=$1", org),
    }

    ingest = worker._ingest

    async def fail_after_ingestion(*args):
        await ingest(*args)
        raise RuntimeError("synthetic rollback")

    monkeypatch.setattr(worker, "_ingest", fail_after_ingestion)
    await worker.inbox.enqueue(org, "whatsapp", delivery(failed), "synthetic-rollback")
    assert await worker.process_next_batch() == 1
    assert await pg_pool.fetchrow(receipt, failed) is None
    assert await pg_pool.fetchval("SELECT status FROM meta_webhook_inbox WHERE trace_id='synthetic-rollback'") == "pending"


async def test_webhook_proof_requires_ninety_days_since_conclusion_policy_and_holds(pg_pool):
    org, worker = await create_worker(pg_pool)
    digest = await conclude_synthetic_receipt(pg_pool, org, worker, "synthetic-conclusion-age")
    record = await current_disposition(pg_pool, org, digest)
    assert await pg_pool.execute("""UPDATE webhook_idempotency
        SET created_at=statement_timestamp()-interval '180 days'
        WHERE organization_id=$1 AND receipt_key_sha256=$2""", org, digest) == "UPDATE 1"
    async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
        with pytest.raises(RestoreBlocked, match="currently due"):
            await capture_webhook_replay_proofs(conn, org, [], [record])
    assert await pg_pool.execute("""UPDATE webhook_idempotency
        SET concluded_at=statement_timestamp()-interval '91 days'
        WHERE organization_id=$1 AND receipt_key_sha256=$2""", org, digest) == "UPDATE 1"
    async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
        assert await capture_webhook_replay_proofs(conn, org, [], [record]) == [record]
        with pytest.raises(RestoreBlocked, match="currently due"):
            await capture_webhook_replay_proofs(conn, org, [], [dict(record, approval_sha256="0"*64)])
    await pg_pool.execute("""INSERT INTO gdpr_retention_holds(organization_id,hold_id,category,scope,scope_id,
        reason_code,authority_reference,approved_by,approved_at,review_by)
        VALUES($1,$2,'technical_receipts','record',$3,'litigation','qa:hold','qa',clock_timestamp(),
               clock_timestamp()+interval '1 day')""", org, uuid4(), uuid4())
    async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
        with pytest.raises(RestoreBlocked, match="currently due"):
            await capture_webhook_replay_proofs(conn, org, [], [record])

    for role in ("anon", "authenticated"):
        assert not await pg_pool.fetchval("SELECT has_table_privilege($1,'webhook_idempotency','SELECT')", role)
    assert not await pg_pool.fetchval("SELECT has_table_privilege('service_role','webhook_idempotency','DELETE')")
    assert not await pg_pool.fetchval("""SELECT has_column_privilege(
        'service_role','webhook_idempotency','concluded_at','INSERT')""")
    assert not await pg_pool.fetchval("""SELECT has_column_privilege(
        'service_role','webhook_idempotency','organization_id','SELECT')""")
    async with pg_pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            # Supabase's service_role bypasses RLS. The disposable fixture's
            # stand-in does not, so mirror the privilege only in this test.
            await conn.execute("ALTER ROLE service_role BYPASSRLS")
            await conn.execute("SET LOCAL ROLE service_role")
            assert await dedup_check(conn, "synthetic-service-role-key", "status", "delivered")
            assert not await dedup_check(conn, "synthetic-service-role-key", "status", "delivered")
        finally:
            await transaction.rollback()
