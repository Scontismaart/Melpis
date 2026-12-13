"""Exercise the actual tenant maintenance path against signed v5 pins."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import secrets
from time import time
from uuid import uuid4

import asyncpg
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from src.core.gdpr.checkpoint_pages import publish_checkpoint_pages
from src.core.gdpr.independent_tip import IndependentTipStore
from src.core.gdpr.journal_publication import LocalJournalStore, publish_checkpoint
from src.core.gdpr.restore_checkpoint import RestoreBlocked
from src.core.gdpr.restore_coordinator import replay_primary_published_erasures
from src.core.gdpr.restore_policy_state import capture_policy_state
from src.core.gdpr.source_checkpoint import capture_committed_checkpoint
from src.core.gdpr.webhook_expiry import expire_ordinary_webhook_receipts
from src.core.workers.webhook_inbox_worker import WebhookInboxWorker
from src.whatsapp.idempotency import dedup_check
from src.whatsapp.repository import Repository
from tests.core.gdpr.test_c24_signed_restore import _docker, _verify_restore_target, restore_target  # noqa: F401
from tests.core.gdpr.test_webhook_replay_proof import (
    conclude_synthetic_receipt, create_worker, current_disposition, delivery, receipt_digest,
)


pytestmark = pytest.mark.asyncio
_AGE = """UPDATE public.webhook_idempotency SET created_at=statement_timestamp()-interval '100 days',
    concluded_at=statement_timestamp()-interval '90 days' WHERE organization_id=$1 AND receipt_key_sha256=$2"""


async def _maintenance(pool, tmp_path, org, *, pending=(), snapshot=b"synthetic"):
    objects, pins = tmp_path / "objects", tmp_path / "pins"
    objects.mkdir(mode=0o700)
    pins.mkdir(mode=0o700)
    store = LocalJournalStore(objects)
    installation = uuid4()
    authority = IndependentTipStore.initialize(pins / "authority.sqlite", installation)
    anchor, backup = authority.current(), "synthetic-expiry"
    keys = dict(verification_key=secrets.token_bytes(32), encryption_key=Fernet.generate_key())
    policy = dict(verification_key=secrets.token_bytes(32), encryption_key=Fernet.generate_key())
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        prior = await capture_committed_checkpoint(conn, authority, store, org, backup, sequence=1, **keys)
        reviewed = await capture_committed_checkpoint(
            conn, authority, store, org, backup, sequence=2, paged_candidate=True,
            pending_webhook_proofs=pending, **keys)
        pin, sealed = await capture_policy_state(
            conn, org, backup_id=backup, sequence=1, installation_id=installation, **policy)
    authority.publish_policy(store, None, pin, sealed, **policy)
    previous = publish_checkpoint(store, installation, prior, **keys)
    authority.advance_checkpoint(store, None, previous, **keys)
    current = publish_checkpoint_pages(store, installation, reviewed, previous_pin=previous, **keys)
    inventory = json.dumps(dict(version=1, installation_id=str(installation), backups=[dict(
        backup_id=backup, manifest_sha256=sha256(snapshot).hexdigest(),
        completed_at=datetime.now(timezone.utc).isoformat(), organizations=[str(org)],
        anchor=dict(sequence=anchor.sequence, sha256=anchor.sha256), exception=None)])).encode()
    args = dict(latest_inventory_sha256=sha256(inventory).hexdigest(),
                checkpoint_verification_key=keys["verification_key"], checkpoint_encryption_key=keys["encryption_key"])
    trust = dict(**args, trusted_public_key=Ed25519PrivateKey.generate().public_key(),
                 journal_encryption_key=Fernet.generate_key(), policy_verification_key=policy["verification_key"],
                 policy_encryption_key=policy["encryption_key"])
    authority.promote_paged_checkpoints(store, inventory, candidates={(org, backup): current}, **trust)

    async def expire(conn, **overrides):
        return await expire_ordinary_webhook_receipts(
            conn, authority, store, org, inventory, **dict(args, **overrides))

    async def replay(restored, destination):
        return await replay_primary_published_erasures(
            restored, authority, store, backup_checkpoint=anchor, backup_id=backup,
            expected_organizations=[org], quarantine_database=destination, ordinary_inventory_bytes=inventory, **trust)

    return expire, replay


async def test_expiry_owner_scope_policy_locks_legacy_and_pending_v5(pg_pool, monkeypatch, tmp_path):
    monkeypatch.delenv("GDPR_RETENTION_EXECUTION_ENABLED", raising=False)
    monkeypatch.delenv("GDPR_WEBHOOK_REPLAY_PROOF_TRANSITION_ENABLED", raising=False)
    org, worker = await create_worker(pg_pool)
    second, _ = await create_worker(pg_pool)
    pending = await conclude_synthetic_receipt(pg_pool, org, worker, "pending")
    disposable = await conclude_synthetic_receipt(pg_pool, org, worker, "ordinary")
    fresh = await conclude_synthetic_receipt(pg_pool, org, worker, "recent")
    other = await conclude_synthetic_receipt(pg_pool, second, worker, "other")
    await pg_pool.execute("UPDATE webhook_idempotency SET created_at=now()-interval '100 days'")
    for tenant, key in ((org, pending), (org, disposable), (second, other)):
        assert await pg_pool.execute(_AGE, tenant, key) == "UPDATE 1"
    assert await dedup_check(pg_pool, "legacy", "status", "delivered")
    legacy = await receipt_digest(pg_pool, "legacy")
    record = await current_disposition(pg_pool, org, pending)
    expire, _ = await _maintenance(pg_pool, tmp_path, org, pending=[record])
    async with pg_pool.acquire() as conn:
        assert await expire(conn) == {"eligible": 1, "removed": 0, "protected_checkpoint_keys": 1,
                                      "overdue_webhook_replay_proofs": 0}
        with pytest.raises(RestoreBlocked, match="operationally enabled"):
            await expire(conn, apply=True)
        monkeypatch.setenv("GDPR_RETENTION_EXECUTION_ENABLED", "true")
        with pytest.raises(RestoreBlocked, match="not current"):
            await expire(conn, latest_inventory_sha256="0"*64, apply=True)
        with pytest.raises(RestoreBlocked, match="session"):
            async with conn.transaction():
                await expire(conn, apply=True)
        await conn.execute("SET ROLE service_role")
        try:
            with pytest.raises(RestoreBlocked, match="owner"):
                await expire(conn, apply=True)
        finally:
            await conn.execute("RESET ROLE")
        async with pg_pool.acquire() as hold, hold.transaction():
            await hold.execute("""INSERT INTO gdpr_retention_holds(organization_id,hold_id,category,scope,
                reason_code,authority_reference,approved_by,approved_at,review_by)
                VALUES($1,$2,'security_evidence','organization','litigation','qa:freeze','qa',
                    clock_timestamp(),clock_timestamp()+interval '1 day')""", org, uuid4())
            with pytest.raises(RestoreBlocked, match="busy"):
                await expire(conn, apply=True)
        with pytest.raises(RestoreBlocked, match="held"):
            await expire(conn, apply=True)
        await conn.execute("""INSERT INTO gdpr_retention_hold_events(organization_id,hold_id,event_id,
            kind,authority_reference,approved_by,occurred_at)
            SELECT organization_id,hold_id,$2,'released','qa:release','qa',clock_timestamp()
            FROM gdpr_retention_holds WHERE organization_id=$1""", org, uuid4())
        assert (await expire(conn, apply=True))["removed"] == 1
        assert (await expire(conn, apply=True))["removed"] == 0
        assert {row[0] for row in await conn.fetch("SELECT receipt_key_sha256 FROM webhook_idempotency")} == {
            pending, fresh, other, legacy}
        await conn.execute("""INSERT INTO gdpr_policies(organization_id,category,version,erasure_allowed,
            retention_days,legal_hold,approval_reference,approved_by,approved_at,valid_until)
            VALUES($1,'technical_receipts','v2',true,90,false,'qa:expired','qa',
                clock_timestamp()-interval '2 days',clock_timestamp()-interval '1 day')""", org)
        with pytest.raises(RestoreBlocked, match="policy"):
            await expire(conn, apply=True)


async def test_signed_restore_reexpires_ordinary_without_new_proof(
    restore_target, pg_pool, tmp_path, monkeypatch,
):
    container, dsn, principal, source = restore_target
    await _verify_restore_target(container)
    monkeypatch.setenv("GDPR_RETENTION_EXECUTION_ENABLED", "true")
    monkeypatch.delenv("GDPR_WEBHOOK_REPLAY_PROOF_TRANSITION_ENABLED", raising=False)
    org, worker = await create_worker(pg_pool)
    digest = await conclude_synthetic_receipt(pg_pool, org, worker, "old")
    await current_disposition(pg_pool, org, digest)
    await pg_pool.execute(_AGE, org, digest)
    await worker.inbox.enqueue(org, "whatsapp", delivery("uncertain"), "in-flight")
    await pg_pool.execute("UPDATE meta_webhook_inbox SET created_at=now()-interval '1 hour' WHERE status='pending'")
    cipher = Fernet(Fernet.generate_key())
    encrypted = cipher.encrypt(await _docker("exec", container, "pg_dump", "-U", principal, "-d", source,
                                             "--no-owner", "--no-privileges", "--format=plain"))
    expire, replay = await _maintenance(pg_pool, tmp_path, org, snapshot=encrypted)
    async with pg_pool.acquire() as conn:
        result = await expire(conn, apply=True)
        assert result["removed"] == 1 and result["protected_checkpoint_keys"] == 0
    destination = "melpis_c24_restore_dst_" + uuid4().hex[:12]
    await _docker("exec", container, "createdb", "-U", principal, destination)
    await _docker("exec", container, "psql", "-U", principal, "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                  "-c", f'REVOKE CONNECT ON DATABASE "{destination}" FROM PUBLIC')
    await _docker("exec", "-i", container, "psql", "-X", "-v", "ON_ERROR_STOP=1",
                  "-U", principal, "-d", destination, input_bytes=cipher.decrypt(encrypted))
    async with asyncpg.create_pool(dsn.rsplit("/", 1)[0] + "/" + destination, min_size=1, max_size=1) as restored:
        assert (await replay(restored, destination))["traffic_authorized"] is False
        async with restored.acquire() as conn:
            assert (await expire(conn, apply=True))["removed"] == 1
            assert (await expire(conn, apply=True))["removed"] == 0
        monkeypatch.setenv("MELPIS_META_RESUME_AFTER", str(int(time()) - 310))
        worker = WebhookInboxWorker(Repository(restored))
        assert await worker.process_next_batch() == 0
        regrouped = delivery("old", "new")
        regrouped["entry"][0]["changes"][0]["value"]["statuses"][0]["timestamp"] = str(int(time()) - 91 * 86400)
        await worker.inbox.enqueue(org, "whatsapp", regrouped, "regrouped")
        assert await worker.process_next_batch() == 1
        assert await restored.fetchval("SELECT count(*) FROM webhook_idempotency") == 1
        assert await restored.fetchval("SELECT receipt_key_sha256 FROM webhook_idempotency") == (
            await receipt_digest(restored, "new"))
