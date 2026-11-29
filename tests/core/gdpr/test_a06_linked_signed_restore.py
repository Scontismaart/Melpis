"""Opt-in encrypted restore proofs for linked bookings and their dependencies."""

import json
import secrets
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID, uuid4

import asyncpg
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.core.gdpr.checkpoint_pages import publish_checkpoint_pages
from src.core.gdpr.independent_tip import IndependentTipStore
from src.core.gdpr.journal_publication import LocalJournalStore, publish_checkpoint
from src.core.gdpr.restore_checkpoint import RestoreBlocked
from src.core.gdpr.restore_coordinator import replay_primary_published_erasures
from src.core.gdpr.restore_policy_state import capture_policy_state
from src.core.gdpr.source_checkpoint import (
    capture_committed_checkpoint,
    ordinary_rehearsal_statement,
    purge_inventory_covered_ordinary_bookings,
)
from src.core.billing.webhook_handler import handle_stripe_webhook
from src.core.calendar.lifecycle import CalendarLifecycle
from src.core.calendar.repository import CalendarQueue
from tests.core.gdpr.test_c24_signed_restore import _docker, _verify_restore_target, restore_target
from tests.core.gdpr.test_ordinary_booking_dependency_evidence import (
    calendar_fixture, fake_calendar_service, payment_event,
)
from tests.core.gdpr.test_ordinary_booking_retention_plan import _candidate


async def _settled_dependencies(pool, repo, monkeypatch):
    env, booking, epoch, revision, event_id, receipt = await calendar_fixture(pool)
    org = env.org
    monkeypatch.setenv("GDPR_PROVIDER_ERASURE_EXECUTION_ENABLED", "true")
    queue = CalendarQueue(pool)
    event = {"id": event_id, "status": "confirmed", "etag": "etag",
             "extendedProperties": {"private": {"organization_id": str(org), "booking_id": str(booking),
                                                "connection_epoch": str(epoch), "revision": str(revision)}}}
    service, provider = fake_calendar_service(pool, queue, [event, None])
    claim, = await queue.claim(organization_id=org, booking_id=booking)
    await CalendarLifecycle(service).run(claim)
    provider.events.return_value.delete.assert_called_once_with(calendarId="primary", eventId=event_id)
    await pool.execute("""UPDATE bookings SET richiede_deposito=true,payment_status='pending',
        deposit_amount_minor=1200,deposit_currency='eur',deposit_session_id='cs_test_a06'
        WHERE organization_id=$1 AND id=$2""", org, booking)
    result = await handle_stripe_webhook(payment_event(env, booking), repo, 7)
    assert result["action"] == "deposit_paid"
    deposit = await _deposit_facts(pool, org, booking)
    await pool.execute("""INSERT INTO c24_private.booking_stripe_deposit_dispositions
        (organization_id,booking_id,receipt_id,reference,valid_until)
        VALUES($1,$2,$3,'synthetic:finance-review',clock_timestamp()+interval '1 day')""",
        org, booking, deposit["receipt_id"])
    return env, booking, receipt, deposit


async def _deposit_facts(pool, org, booking):
    return await pool.fetchrow("""SELECT e.*, s.processed_at
        FROM c24_private.booking_stripe_deposit_evidence e
        JOIN processed_stripe_events s ON s.organization_id=e.organization_id AND s.event_id=e.event_id
        WHERE e.organization_id=$1 AND e.booking_id=$2""", org, booking)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_dependencies", [False, True], ids=["before-completion", "verified-dependencies"])
async def test_linked_booking_replays_from_signed_backup(
    restore_target, pg_pool, repo, tmp_path, monkeypatch, with_dependencies,
):
    from src.core.gdpr.source_checkpoint import capture_ordinary_booking_backup_preimage

    container, dsn, principal, source_db = restore_target
    await _verify_restore_target(container)
    monkeypatch.setenv("GDPR_RETENTION_EXECUTION_ENABLED", "true")
    cipher = Fernet(Fernet.generate_key())
    source_message, inbox, outbound = uuid4(), uuid4(), uuid4()
    provider_id = f"synthetic-{source_message}"
    encrypted = None

    async def capture():
        nonlocal encrypted
        image = await _docker("exec", container, "pg_dump", "-U", principal, "-d", source_db,
                              "--no-owner", "--no-privileges", "--format=plain")
        encrypted = cipher.encrypt(image)

    async def seed_link_and_capture():
        async with pg_pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("SELECT id, organization_id, id_conversazione FROM bookings")
            org, conversation = row["organization_id"], UUID(row["id_conversazione"])
            await conn.execute("""INSERT INTO messages(id,organization_id,conversation_id,wam_id,direction,message_type,
                content,content_text,status,handling_type)
                VALUES($1,$2,$3,$4,'inbound','text','{}'::jsonb,'Synthetic','handled','ai_handled')""",
                source_message, org, conversation, provider_id)
            await conn.execute("""INSERT INTO meta_webhook_inbox(id,organization_id,channel,event_key,payload,trace_id,status)
                VALUES($1,$2,'whatsapp','synthetic-linked','{}'::jsonb,'synthetic-linked','completed')""", inbox, org)
            await conn.execute("""INSERT INTO inbound_worker_receipts(organization_id,inbox_id,message_id)
                VALUES($1,$2,$3)""", org, inbox, source_message)
            await conn.execute("UPDATE bookings SET source_message_id=$3 WHERE organization_id=$1 AND id=$2",
                               org, row["id"], str(source_message))
            await conn.execute("""INSERT INTO messages(id,organization_id,conversation_id,direction,message_type,
                content,content_text,status,idempotency_key)
                VALUES($1,$2,$3,'outbound','text','{}'::jsonb,'Synthetic confirmation','delivered',$4)""",
                outbound, org, conversation, f"booking-confirm:{org}:{source_message}")
            await conn.execute("""INSERT INTO booking_confirmation_outbox
                (organization_id,booking_id,inbound_message_id,outbound_message_id,status,scheduled_at)
                VALUES($1,$2,$3,$4,'scheduled',clock_timestamp())""", org, row["id"], source_message, outbound)
        await capture()

    if with_dependencies:
        env, booking, calendar_receipt, deposit = await _settled_dependencies(pg_pool, repo, monkeypatch)
        await capture()
    else:
        env, booking, _ = await _candidate(pg_pool, conversation_linked=True, before_completion=seed_link_and_capture)
    org, backup_id = env.org, "synthetic-linked-booking"
    async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
        plan = json.loads(await conn.fetchval("SELECT ordinary_completed_booking_retention_plan($1,$2)", org, booking))
    if with_dependencies:
        assert plan["dependencies"]["calendar"]["receipt_id"] == str(calendar_receipt)
        assert plan["dependencies"]["stripe_deposit"]["receipt_id"] == str(deposit["receipt_id"])
    else:
        assert plan["source"]["message_id"] == str(source_message)
        assert plan["source"]["outbound_ids"] == [str(outbound)]
        # A later change of the source is not completion evidence, even
        # within the same tenant. Roll back the injected drift before capture.
        async with pg_pool.acquire() as conn:
            with pytest.raises(RuntimeError, match="synthetic rollback"):
                async with conn.transaction():
                    await conn.execute("UPDATE bookings SET source_message_id=$3 WHERE organization_id=$1 AND id=$2",
                                       org, booking, str(uuid4()))
                    assert not await conn.fetchval("SELECT ordinary_booking_retention_plan_locked($1,$2)", org, booking)
                    raise RuntimeError("synthetic rollback")

    store_dir, pins = tmp_path / "objects", tmp_path / "pins"
    store_dir.mkdir(mode=0o700)
    pins.mkdir(mode=0o700)
    store = LocalJournalStore(store_dir)
    authority = IndependentTipStore.initialize(pins / "authority.sqlite", uuid4())
    signer = Ed25519PrivateKey.generate()
    key, checkpoint_cipher, journal_key = secrets.token_bytes(32), Fernet.generate_key(), Fernet.generate_key()
    policy_key, policy_cipher = secrets.token_bytes(32), Fernet.generate_key()
    anchor = authority.current()
    authority.approve_segment_epoch(anchor, signer.public_key(), journal_key)
    trust = dict(trusted_public_key=signer.public_key(), journal_encryption_key=journal_key,
                 checkpoint_verification_key=key, checkpoint_encryption_key=checkpoint_cipher,
                 policy_verification_key=policy_key, policy_encryption_key=policy_cipher)
    restored_db = "melpis_c24_restore_dst_" + uuid4().hex[:12]
    await _docker("exec", container, "createdb", "-U", principal, restored_db)
    await _docker("exec", container, "psql", "-U", principal, "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                  "-c", f'REVOKE CONNECT ON DATABASE "{restored_db}" FROM PUBLIC')
    await _docker("exec", "-i", container, "psql", "-X", "-v", "ON_ERROR_STOP=1",
                  "-U", principal, "-d", restored_db, input_bytes=cipher.decrypt(encrypted))
    restored = await asyncpg.create_pool(dsn.rsplit("/", 1)[0] + "/" + restored_db, min_size=1, max_size=1)
    try:
        async with restored.acquire() as conn, conn.transaction(readonly=True):
            assert await conn.fetchval(
                "SELECT EXISTS(SELECT FROM ordinary_booking_completion_evidence WHERE organization_id=$1 AND booking_id=$2)",
                org, booking) is with_dependencies
            preimage = await capture_ordinary_booking_backup_preimage(
                conn, org, booking, plan, quarantine_database=restored_db)
        async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
            baseline = await capture_committed_checkpoint(
                conn, authority, store, org, backup_id, sequence=1, verification_key=key,
                encryption_key=checkpoint_cipher)
            policy_pin, sealed = await capture_policy_state(
                conn, org, installation_id=authority.installation_id, backup_id=backup_id,
                sequence=1, verification_key=policy_key, encryption_key=policy_cipher)
        predecessor = publish_checkpoint(store, authority.installation_id, baseline, verification_key=key,
                                         encryption_key=checkpoint_cipher)
        authority.advance_checkpoint(store, None, predecessor, verification_key=key, encryption_key=checkpoint_cipher)
        async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
            payload = await capture_committed_checkpoint(
                conn, authority, store, org, backup_id, sequence=2, verification_key=key,
                encryption_key=checkpoint_cipher, prior_pin=predecessor, pending_ordinary_bookings=(booking,),
                pending_ordinary_preimages={booking: {backup_id: preimage}}, paged_candidate=True)
        authority.publish_policy(store, None, policy_pin, sealed,
                                 verification_key=policy_key, encryption_key=policy_cipher)
        pin = publish_checkpoint_pages(store, authority.installation_id, payload,
                                       verification_key=key, encryption_key=checkpoint_cipher, previous_pin=predecessor)
        inventory = json.dumps(dict(version=1, installation_id=str(authority.installation_id), backups=[
            dict(backup_id=backup_id, manifest_sha256=sha256(encrypted).hexdigest(),
                 completed_at=datetime.now(timezone.utc).isoformat(), organizations=[str(org)],
                 anchor=dict(sequence=anchor.sequence, sha256=anchor.sha256), exception=None)])).encode()
        inventory_digest = sha256(inventory).hexdigest()
        authority.promote_paged_checkpoints(store, inventory, candidates={(org, backup_id): pin},
                                           latest_inventory_sha256=inventory_digest, **trust)
        replay_args = dict(backup_checkpoint=anchor, backup_id=backup_id, expected_organizations=[org],
                           quarantine_database=restored_db, ordinary_inventory_bytes=inventory,
                           latest_inventory_sha256=inventory_digest, **trust)
        if not with_dependencies:
            await restored.execute("UPDATE messages SET content_text='Changed' WHERE organization_id=$1 AND id=$2",
                                   org, outbound)
            with pytest.raises(RestoreBlocked, match="backup preimage"):
                await replay_primary_published_erasures(restored, authority, store, **replay_args)
            assert await restored.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)",
                                           org, booking)
            await restored.execute("""UPDATE messages SET content_text='Synthetic confirmation'
                WHERE organization_id=$1 AND id=$2""", org, outbound)
        for _ in range(2):
            result = await replay_primary_published_erasures(restored, authority, store, **replay_args)
            assert result["traffic_authorized"] is False
        assert not await restored.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)",
                                           org, booking)
        if with_dependencies:
            assert await _deposit_facts(restored, org, booking) == deposit
            assert await restored.fetchval("""SELECT verified_at IS NOT NULL FROM c24_private.booking_calendar_dispositions
                WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", org, booking, calendar_receipt)
            assert not await restored.fetchval("""SELECT EXISTS(SELECT FROM external_booking_sync
                WHERE organization_id=$1 AND internal_booking_id=$2)""", org, booking)
        else:
            assert await restored.fetchval("SELECT EXISTS(SELECT FROM messages WHERE organization_id=$1 AND id=$2)",
                                           org, source_message)
            assert not await restored.fetchval("SELECT EXISTS(SELECT FROM messages WHERE organization_id=$1 AND id=$2)",
                                               org, outbound)
            for source_alias in (str(source_message), provider_id):
                with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                    await restored.execute("""INSERT INTO bookings(id,organization_id,nome_cliente,telefono,data,ora,coperti,
                         stato,source_message_id) VALUES($1,$2,'Synthetic','','2024-01-10','10:00',1,'in_attesa',$3)""",
                        uuid4(), org, source_alias)
        signature = signer.sign(ordinary_rehearsal_statement(org, inventory_digest, anchor, {backup_id: (pin, policy_pin)}))
        async with pg_pool.acquire() as conn, conn.transaction():
            assert await purge_inventory_covered_ordinary_bookings(
                conn, authority, store, org, inventory, latest_inventory_sha256=inventory_digest,
                rehearsal_proof=signature, **trust) == 1
        assert not await pg_pool.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)",
                                          org, booking)
        if with_dependencies:
            assert await _deposit_facts(pg_pool, org, booking) == deposit
            assert (await handle_stripe_webhook(payment_event(env, booking), repo, 7))["action"] == "duplicate"
    finally:
        await restored.close()
        await _docker("exec", container, "dropdb", "-U", principal, restored_db)
