"""Encrypted synthetic recovery of minimized SQL117 webhook proof."""

import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import secrets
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
from src.core.gdpr.webhook_replay_proof import (
    expire_inventory_covered_webhook_receipts, plan_webhook_replay_renewal,
)
from src.whatsapp.idempotency import dedup_check
from tests.core.gdpr.test_c24_signed_restore import _docker, _verify_restore_target, restore_target  # noqa: F401
from tests.core.gdpr.test_webhook_replay_proof import (
    conclude_synthetic_receipt, create_worker, current_disposition, delivery, receipt_digest,
)


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("preimage", "renew"), [
    pytest.param("ordinary", False, id="ordinary-preimage"),
    pytest.param("missing", False, id="before-receipt"),
    pytest.param("ordinary", True, id="renewed-ordinary-preimage"),
    pytest.param("missing", True, id="renewed-before-receipt"),
    pytest.param("minimized", True, id="renewed-previous-proof"),
])
async def test_minimized_receipt_remains_idempotent_after_signed_older_backup_restore(
    restore_target, pg_pool, tmp_path, monkeypatch, preimage, renew,
):
    container, dsn, principal, source_db = restore_target
    await _verify_restore_target(container)
    org, worker = await create_worker(pg_pool)
    external_id = "synthetic-webhook-older-snapshot"
    digest = await receipt_digest(pg_pool, external_id)
    record = await current_disposition(pg_pool, org, digest)
    backup_cipher = Fernet(Fernet.generate_key())

    async def snapshot():
        plain = await _docker("exec", container, "pg_dump", "-U", principal, "-d", source_db,
                              "--no-owner", "--no-privileges", "--format=plain")
        return backup_cipher.encrypt(plain)

    if preimage == "missing":
        encrypted = await snapshot()
    assert await conclude_synthetic_receipt(pg_pool, org, worker, external_id) == digest
    if preimage == "ordinary":
        encrypted = await snapshot()
    assert await pg_pool.execute("""UPDATE webhook_idempotency
        SET created_at=statement_timestamp()-interval '92 days', concluded_at=statement_timestamp()-interval '91 days'
        WHERE organization_id=$1 AND receipt_key_sha256=$2""", org, digest) == "UPDATE 1"

    objects, pins = tmp_path / "objects", tmp_path / "pins"
    objects.mkdir(mode=0o700)
    pins.mkdir(mode=0o700)
    store = LocalJournalStore(objects)
    installation = uuid4()
    authority = IndependentTipStore.initialize(pins / "authority.sqlite", installation)
    anchor, backup_id = authority.current(), "synthetic-webhook-older"
    signer = Ed25519PrivateKey.generate()
    checkpoint_keys = dict(verification_key=secrets.token_bytes(32), encryption_key=Fernet.generate_key())
    policy_keys = dict(verification_key=secrets.token_bytes(32), encryption_key=Fernet.generate_key())
    trust = dict(trusted_public_key=signer.public_key(), journal_encryption_key=Fernet.generate_key(),
        checkpoint_verification_key=checkpoint_keys["verification_key"],
        checkpoint_encryption_key=checkpoint_keys["encryption_key"],
        policy_verification_key=policy_keys["verification_key"], policy_encryption_key=policy_keys["encryption_key"])
    async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
        legacy = await capture_committed_checkpoint(conn, authority, store, org, backup_id,
                                                    sequence=1, **checkpoint_keys)
        planned = await capture_committed_checkpoint(conn, authority, store, org, backup_id,
            sequence=2, paged_candidate=True, pending_webhook_proofs=[record], **checkpoint_keys)
        policy_pin, policy = await capture_policy_state(conn, org, backup_id=backup_id, sequence=1,
            installation_id=installation, **policy_keys)
    if preimage == "minimized":
        async with pg_pool.acquire() as conn, conn.transaction():
            assert await conn.fetchval("SELECT public.apply_webhook_replay_proof($1,$2,$3,$4,false)",
                org, digest, datetime.fromisoformat(record["review_at"]), record["approval_sha256"])
        encrypted = await snapshot()
    assert planned["webhook_replay_proofs"] == [record]
    assert external_id not in json.dumps(planned)
    inventory = json.dumps(dict(version=1, installation_id=str(installation), backups=[dict(
        backup_id=backup_id, manifest_sha256=sha256(encrypted).hexdigest(),
        completed_at=datetime.now(timezone.utc).isoformat(), organizations=[str(org)],
        anchor=dict(sequence=anchor.sequence, sha256=anchor.sha256), exception=None)])).encode()
    inventory_digest = sha256(inventory).hexdigest()
    legacy_pin = publish_checkpoint(store, installation, legacy, **checkpoint_keys)
    authority.advance_checkpoint(store, None, legacy_pin, **checkpoint_keys)
    authority.publish_policy(store, None, policy_pin, policy, **policy_keys)
    paged_pin = publish_checkpoint_pages(store, installation, planned, previous_pin=legacy_pin, **checkpoint_keys)
    with pytest.raises(RestoreBlocked):
        publish_checkpoint_pages(store, installation, dict(legacy, version="c24-restore-v5", sequence=3,
            ordinary_booking_purges=[]), previous_pin=paged_pin, **checkpoint_keys)
    authority.promote_paged_checkpoints(store, inventory, latest_inventory_sha256=inventory_digest,
        candidates={(org, backup_id): paged_pin}, **trust)

    monkeypatch.setenv("GDPR_RETENTION_EXECUTION_ENABLED", "true")
    monkeypatch.delenv("GDPR_WEBHOOK_REPLAY_PROOF_TRANSITION_ENABLED", raising=False)
    expire_args = dict(latest_inventory_sha256=inventory_digest, **trust)
    async with pg_pool.acquire() as conn, conn.transaction():
        with pytest.raises(RestoreBlocked, match="not operationally enabled"):
            await expire_inventory_covered_webhook_receipts(conn, authority, store, org, inventory, **expire_args)
        assert not await conn.fetchval("SELECT public.apply_webhook_replay_proof($1,$2,$3,$4,true)",
            org, digest, datetime.fromisoformat(record["review_at"]), record["approval_sha256"])
    monkeypatch.setenv("GDPR_WEBHOOK_REPLAY_PROOF_TRANSITION_ENABLED", "true")
    async with pg_pool.acquire() as conn, conn.transaction():
        assert await expire_inventory_covered_webhook_receipts(conn, authority, store, org, inventory, **expire_args) == 1
        concurrent = asyncio.create_task(dedup_check(pg_pool, external_id, "status", "delivered"))
        await asyncio.sleep(0)
    assert await asyncio.wait_for(concurrent, timeout=5) is False

    async def assert_proof(database):
        proof = await database.fetchrow("""SELECT organization_id,created_at,concluded_at,replay_approval_sha256
            FROM webhook_idempotency WHERE receipt_key_sha256=$1""", digest)
        assert dict(proof) == {"organization_id": org, "created_at": None, "concluded_at": None,
                               "replay_approval_sha256": record["approval_sha256"]}
        assert await dedup_check(database, external_id, "status", "delivered") is False

    await assert_proof(pg_pool)
    migration = next(Path("src/core/db/migrations").glob("120_*.sql")).read_text(encoding="utf-8")
    await pg_pool.execute(migration)
    await assert_proof(pg_pool)
    await worker.inbox.enqueue(org, "whatsapp", delivery("synthetic-fresh-grouped", external_id), "synthetic-regrouped")
    assert await worker.process_next_batch() == 1
    await assert_proof(pg_pool)

    if renew:
        new_reference = "qa:explicit-synthetic-renewal"
        deadline = datetime.fromisoformat(record["review_at"]) + timedelta(hours=2)
        successor = plan_webhook_replay_renewal(record, review_at=deadline,
                                               approval_sha256=sha256(new_reference.encode()).hexdigest())
        async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
            with pytest.raises(RestoreBlocked, match="lacks current disposition"):
                await capture_committed_checkpoint(conn, authority, store, org, backup_id,
                    sequence=3, prior_pin=paged_pin, paged_candidate=True,
                    pending_webhook_proofs=[successor], **checkpoint_keys)
        await pg_pool.execute("""INSERT INTO gdpr_policies(organization_id,category,version,erasure_allowed,
            retention_days,legal_hold,approval_reference,approved_by,approved_at,valid_until)
            VALUES($1,'security_evidence','v2',false,NULL,false,$2,'qa',clock_timestamp(),$3)""",
            org, new_reference, deadline)
        async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
            renewed = await capture_committed_checkpoint(conn, authority, store, org, backup_id,
                sequence=3, prior_pin=paged_pin, paged_candidate=True,
                pending_webhook_proofs=[successor], **checkpoint_keys)
            renewal_policy_pin, renewal_policy = await capture_policy_state(conn, org, backup_id=backup_id,
                sequence=2, installation_id=installation, **policy_keys)
        assert renewed["webhook_replay_proofs"] == [successor]
        with pytest.raises(RestoreBlocked, match="omits prior webhook replay proof"):
            publish_checkpoint_pages(store, installation,
                dict(renewed, webhook_replay_proofs=[dict(successor, predecessor_sha256=["a"*64])]),
                previous_pin=paged_pin, **checkpoint_keys)
        renewal_pin = publish_checkpoint_pages(store, installation, renewed, previous_pin=paged_pin, **checkpoint_keys)
        authority.publish_policy(store, policy_pin, renewal_policy_pin, renewal_policy, **policy_keys)
        authority.promote_paged_checkpoints(store, inventory, latest_inventory_sha256=inventory_digest,
            candidates={(org, backup_id): renewal_pin}, **trust)
        async with pg_pool.acquire() as conn, conn.transaction():
            assert await expire_inventory_covered_webhook_receipts(conn, authority, store, org, inventory, **expire_args) == 1
            concurrent = asyncio.create_task(dedup_check(pg_pool, external_id, "status", "delivered"))
            await asyncio.sleep(0)
        assert await asyncio.wait_for(concurrent, timeout=5) is False
        record = successor
        await assert_proof(pg_pool)
        async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
            recaptured = await capture_committed_checkpoint(conn, authority, store, org, backup_id,
                sequence=4, prior_pin=renewal_pin, paged_candidate=True, **checkpoint_keys)
        assert recaptured["webhook_replay_proofs"] == [successor]

    restored_db = "melpis_c24_restore_dst_" + uuid4().hex[:12]
    await _docker("exec", container, "createdb", "-U", principal, restored_db)
    await _docker("exec", container, "psql", "-U", principal, "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                  "-c", f'REVOKE CONNECT ON DATABASE "{restored_db}" FROM PUBLIC')
    await _docker("exec", "-i", container, "psql", "-X", "-v", "ON_ERROR_STOP=1",
                  "-U", principal, "-d", restored_db, input_bytes=backup_cipher.decrypt(encrypted))
    restored = await asyncpg.create_pool(dsn.rsplit("/", 1)[0] + "/" + restored_db, min_size=1, max_size=1)
    try:
        assert (await restored.fetchval("SELECT count(*) FROM webhook_idempotency WHERE receipt_key_sha256=$1",
                                        digest)) == (0 if preimage == "missing" else 1)
        if preimage == "ordinary":
            async with restored.acquire() as conn, conn.transaction():
                for category, version, expiry, hold in (
                    ("technical_receipts", "withdrawn", "7 days", True),
                    ("technical_receipts", "expired", "-1 day", False),
                    ("security_evidence", "withdrawn", "7 days", True),
                ):
                    mutation = conn.transaction()
                    await mutation.start()
                    try:
                        await conn.execute("""INSERT INTO gdpr_policies(organization_id,category,version,erasure_allowed,
                            retention_days,legal_hold,approval_reference,approved_by,approved_at,valid_until)
                            VALUES($1,$2,$3,true,90,$4,'qa:replacement','qa',
                                CASE WHEN $5 LIKE '-%' THEN statement_timestamp()-interval '2 days'
                                     ELSE statement_timestamp() END,statement_timestamp()+$5::text::interval)""",
                            org, category, version, hold, expiry)
                        assert not await conn.fetchval("SELECT public.apply_webhook_replay_proof($1,$2,$3,$4,true)",
                            org, digest, datetime.fromisoformat(record["review_at"]), record["approval_sha256"])
                        assert await conn.fetchval("SELECT created_at IS NOT NULL FROM webhook_idempotency WHERE receipt_key_sha256=$1",
                                                   digest)
                    finally:
                        await mutation.rollback()
        # Turning future source transitions off cannot disable a signed
        # proof which is already required for recovery.
        monkeypatch.delenv("GDPR_WEBHOOK_REPLAY_PROOF_TRANSITION_ENABLED")
        for _ in range(2):
            result = await replay_primary_published_erasures(restored, authority, store, backup_checkpoint=anchor,
                backup_id=backup_id, expected_organizations=[org], quarantine_database=restored_db,
                ordinary_inventory_bytes=inventory, latest_inventory_sha256=inventory_digest, **trust)
            assert result["traffic_authorized"] is False
        await assert_proof(restored)
    finally:
        await restored.close()
