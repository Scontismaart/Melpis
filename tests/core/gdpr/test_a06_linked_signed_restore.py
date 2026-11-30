"""Opt-in encrypted restore proofs for linked bookings and their dependencies."""

import json
import secrets
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID, uuid4

import asyncpg
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.core.gdpr.checkpoint_pages import publish_checkpoint_pages
from src.core.gdpr.dependency_replay import capture_dependency_authority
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


async def _settled_dependencies(pool, repo, monkeypatch, before_verification=None):
    env, booking, epoch, revision, event_id, receipt = await calendar_fixture(pool)
    org = env.org
    monkeypatch.setenv("GDPR_PROVIDER_ERASURE_EXECUTION_ENABLED", "true")
    queue = CalendarQueue(pool)
    event = {"id": event_id, "status": "confirmed", "etag": "etag",
             "extendedProperties": {"private": {"organization_id": str(org), "booking_id": str(booking),
                                                "connection_epoch": str(epoch), "revision": str(revision)}}}
    service, provider = fake_calendar_service(pool, queue, [event, None])
    if before_verification is not None:
        await before_verification()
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
@pytest.mark.parametrize("variant", [
    "before-completion", "verified-dependencies", "renewed-dependencies", "missing-original-facts",
])
async def test_linked_booking_replays_from_signed_backup(
    restore_target, pg_pool, repo, tmp_path, monkeypatch, variant,
):
    from src.core.gdpr.source_checkpoint import capture_ordinary_booking_backup_preimage

    container, dsn, principal, source_db = restore_target
    await _verify_restore_target(container)
    monkeypatch.setenv("GDPR_RETENTION_EXECUTION_ENABLED", "true")
    cipher = Fernet(Fernet.generate_key())
    source_message, inbox, outbound = uuid4(), uuid4(), uuid4()
    provider_id = f"synthetic-{source_message}"
    encrypted = None
    with_dependencies = variant != "before-completion"
    renewed = variant == "renewed-dependencies"
    missing_original = variant == "missing-original-facts"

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
        env, booking, calendar_receipt, deposit = await _settled_dependencies(
            pg_pool, repo, monkeypatch, before_verification=capture if missing_original else None)
        if not missing_original:
            await capture()
        original_calendar_receipt = calendar_receipt
        if renewed:
            await pg_pool.execute("""UPDATE c24_private.booking_calendar_dispositions SET revoked_at=clock_timestamp()
                WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""",
                env.org, booking, calendar_receipt)
            await pg_pool.execute("""UPDATE c24_private.booking_stripe_deposit_dispositions SET revoked_at=clock_timestamp()
                WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""",
                env.org, booking, deposit["receipt_id"])
            calendar_receipt, new_accounting_approval = uuid4(), uuid4()
            assert await pg_pool.fetchval("""SELECT public.ordinary_authorize_calendar_retention(
                $1,$2,$3,'synthetic:later-calendar-approval',clock_timestamp()+interval '1 day')""",
                env.org, booking, calendar_receipt)
            assert await pg_pool.fetchval("""SELECT public.ordinary_authorize_stripe_deposit_retention(
                $1,$2,$3,$4,'synthetic:later-finance-approval',clock_timestamp()+interval '1 day')""",
                env.org, booking, deposit["receipt_id"], new_accounting_approval)
            assert not await CalendarQueue(pg_pool).claim(organization_id=env.org, booking_id=booking)
    else:
        env, booking, _ = await _candidate(pg_pool, conversation_linked=True, before_completion=seed_link_and_capture)
    org, backup_id = env.org, "synthetic-linked-booking"
    async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
        plan = json.loads(await conn.fetchval("SELECT ordinary_completed_booking_retention_plan($1,$2)", org, booking))
        replay_authority = (await capture_dependency_authority(conn, org, [plan]))[0] if with_dependencies else None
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
    async def restore_original_image(database):
        await _docker("exec", container, "createdb", "-U", principal, database)
        try:
            await _docker("exec", container, "psql", "-U", principal, "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                          "-c", f'REVOKE CONNECT ON DATABASE "{database}" FROM PUBLIC')
            await _docker("exec", "-i", container, "psql", "-X", "-v", "ON_ERROR_STOP=1",
                          "-U", principal, "-d", database, input_bytes=cipher.decrypt(encrypted))
            return await asyncpg.create_pool(dsn.rsplit("/", 1)[0] + "/" + database, min_size=1, max_size=1)
        except BaseException:
            await _docker("exec", container, "dropdb", "-U", principal, database)
            raise

    restored_db = "melpis_c24_restore_dst_" + uuid4().hex[:12]
    restored = await restore_original_image(restored_db)
    try:
        async with restored.acquire() as conn, conn.transaction(readonly=True):
            assert await conn.fetchval(
                "SELECT EXISTS(SELECT FROM ordinary_booking_completion_evidence WHERE organization_id=$1 AND booking_id=$2)",
                org, booking) is with_dependencies
            if missing_original:
                assert not await conn.fetchval("""SELECT verified_at IS NOT NULL FROM c24_private.booking_calendar_dispositions
                    WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", org, booking, calendar_receipt)
                assert await _deposit_facts(conn, org, booking) is None
                with pytest.raises(RestoreBlocked, match="preimage"):
                    await capture_ordinary_booking_backup_preimage(
                        conn, org, booking, plan, quarantine_database=restored_db, dependency_authority=replay_authority)
                assert await conn.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)",
                                           org, booking)
                return
            if renewed:
                assert not await conn.fetchval("""SELECT EXISTS(SELECT FROM c24_private.booking_calendar_dispositions
                    WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3)""", org, booking, calendar_receipt)
                assert not await conn.fetchval("""SELECT EXISTS(SELECT FROM c24_private.booking_stripe_deposit_dispositions
                    WHERE organization_id=$1 AND booking_id=$2 AND approval_id=$3)""", org, booking, new_accounting_approval)
                assert replay_authority["calendar"]["verification_receipt_id"] == str(original_calendar_receipt)
                assert replay_authority["stripe_deposit"]["approval_id"] == str(new_accounting_approval)
                legacy = await conn.fetchval("SELECT public.ordinary_linked_booking_preimage($1,$2,$3::jsonb)",
                                             org, booking, json.dumps(plan))
                assert legacy is not None  # Capture preceded revocation in the authoritative source.
                for provider, field, replacement in (
                    ("calendar", "verification_sha256", "0" * 64),
                    ("calendar", "verification_receipt_id", str(uuid4())),
                    ("calendar", "revoked_at", replay_authority["calendar"]["approved_at"]),
                    ("stripe_deposit", "fact_sha256", "0" * 64),
                    ("stripe_deposit", "valid_until", replay_authority["stripe_deposit"]["approved_at"]),
                ):
                    altered = deepcopy(replay_authority)
                    altered[provider][field] = replacement
                    assert await conn.fetchval(
                        "SELECT public.ordinary_linked_booking_backup_preimage($1,$2,$3::jsonb,$4::jsonb)",
                        org, booking, json.dumps(plan), json.dumps(altered)) is None
                for provider in ("calendar", "stripe_deposit"):
                    missing = {key: value for key, value in replay_authority.items() if key != provider}
                    assert await conn.fetchval(
                        "SELECT public.ordinary_linked_booking_backup_preimage($1,$2,$3::jsonb,$4::jsonb)",
                        org, booking, json.dumps(plan), json.dumps(missing)) is None
                assert await conn.fetchval(
                    "SELECT public.ordinary_linked_booking_backup_preimage($1,$2,$3::jsonb,$4::jsonb)",
                    org, booking, json.dumps(plan), json.dumps(replay_authority)) == legacy
                assert not await conn.fetchval("""SELECT nullif(current_setting('melpis.booking_dependency_replay',true),'')
                        IS NOT NULL""")
                context_key = "melpis.booking_dependency_replay"
                preimage_sql = "SELECT public.ordinary_linked_booking_backup_preimage($1,$2,$3::jsonb,$4::jsonb)"
                apply_sql = """SELECT public.ordinary_apply_linked_booking_backup_retention(
                    $1,$2,$3::jsonb,$4,$5,$6,$7,$8::jsonb)"""
                authority_json = json.dumps(replay_authority)
                plan_json = json.dumps(plan)
                for caller_context in (
                    "invalid JSON",
                    json.dumps({"organization_id": str(org), "booking_id": str(booking), "dependencies": {}}),
                ):
                    async with conn.transaction():
                        await conn.fetchval("SELECT set_config($1,$2,true)", context_key, caller_context)
                        assert await conn.fetchval(preimage_sql, org, booking, plan_json, authority_json) == legacy
                        assert await conn.fetchval(preimage_sql, uuid4(), booking, plan_json, authority_json) is None
                        assert await conn.fetchval(
                            apply_sql, org, booking, plan_json, "a" * 64, 2, "b" * 64, backup_id, "{}"
                        ) is False
                        assert await conn.fetchval("SELECT current_setting($1)", context_key) == caller_context
                        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="write read committed"):
                            async with conn.transaction():
                                await conn.fetchval(
                                    apply_sql, org, booking, plan_json, "a" * 64, 2, "b" * 64, backup_id,
                                    authority_json,
                                )
                        assert await conn.fetchval("SELECT current_setting($1)", context_key) == caller_context
                        await conn.fetchval("SELECT set_config($1,'',true)", context_key)
            preimage = await capture_ordinary_booking_backup_preimage(
                conn, org, booking, plan, quarantine_database=restored_db,
                **({"dependency_authority": replay_authority} if renewed else {}))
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

        async def refresh_dependency_decisions(sequence, previous):
            async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
                snapshot = await capture_committed_checkpoint(
                    conn, authority, store, org, backup_id, sequence=sequence, verification_key=key,
                    encryption_key=checkpoint_cipher, prior_pin=previous, paged_candidate=True)
            assert snapshot["ordinary_booking_purges"] == payload["ordinary_booking_purges"]
            decision_pin = publish_checkpoint_pages(
                store, authority.installation_id, snapshot, verification_key=key,
                encryption_key=checkpoint_cipher, previous_pin=previous)
            authority.promote_paged_checkpoints(
                store, inventory, candidates={(org, backup_id): decision_pin},
                latest_inventory_sha256=inventory_digest, **trust)
            return decision_pin, snapshot["dependency_authority"][0]

        async def revoke_accounting_approval():
            await pg_pool.execute("""UPDATE c24_private.booking_stripe_deposit_dispositions SET revoked_at=clock_timestamp()
                WHERE organization_id=$1 AND booking_id=$2 AND approval_id=$3""", org, booking, new_accounting_approval)

        if renewed:
            await revoke_accounting_approval()
            blocked_pin, blocked_decision = await refresh_dependency_decisions(3, pin)
            assert blocked_decision["stripe_deposit"]["revoked_at"] is not None
            with pytest.raises(RestoreBlocked, match="current evidence"):
                await replay_primary_published_erasures(restored, authority, store, **replay_args)
            assert await restored.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)",
                                           org, booking)
            new_accounting_approval = uuid4()
            assert await pg_pool.fetchval("""SELECT public.ordinary_authorize_stripe_deposit_retention(
                $1,$2,$3,$4,'synthetic:continued-finance-approval',clock_timestamp()+interval '1 day')""",
                org, booking, deposit["receipt_id"], new_accounting_approval)
            pin, current_decision = await refresh_dependency_decisions(4, blocked_pin)
            assert current_decision["stripe_deposit"]["approval_id"] == str(new_accounting_approval)
            async with restored.acquire() as conn:
                with pytest.raises(RuntimeError, match="synthetic hold rollback"):
                    async with conn.transaction():
                        await conn.execute("""INSERT INTO gdpr_retention_holds(organization_id,hold_id,category,scope,
                            scope_id,reason_code,authority_reference,approved_by,approved_at,review_by)
                            VALUES($1,$2,'completed_bookings_and_stays','record',$3,'litigation','qa:authority',
                                'qa',clock_timestamp(),clock_timestamp()+interval '1 week')""",
                            org, uuid4(), new_accounting_approval)
                        assert await conn.fetchval(
                            "SELECT public.ordinary_linked_booking_backup_preimage($1,$2,$3::jsonb,$4::jsonb)",
                            org, booking, json.dumps(plan), json.dumps(current_decision)) is None
                        raise RuntimeError("synthetic hold rollback")
            for change, undo in (
                ("""UPDATE external_booking_sync SET calendar_id='altered' WHERE organization_id=$1
                       AND internal_booking_id=$2""",
                 """UPDATE external_booking_sync SET calendar_id='primary' WHERE organization_id=$1
                       AND internal_booking_id=$2"""),
                ("""UPDATE processed_stripe_events SET processed_at=processed_at+interval '1 second'
                     WHERE organization_id=$1 AND event_id=(SELECT event_id FROM c24_private.booking_stripe_deposit_evidence
                        WHERE organization_id=$1 AND booking_id=$2)""",
                 """UPDATE processed_stripe_events SET processed_at=processed_at-interval '1 second'
                     WHERE organization_id=$1 AND event_id=(SELECT event_id FROM c24_private.booking_stripe_deposit_evidence
                        WHERE organization_id=$1 AND booking_id=$2)"""),
            ):
                await restored.execute(change, org, booking)
                with pytest.raises(RestoreBlocked):
                    await replay_primary_published_erasures(restored, authority, store, **replay_args)
                assert await restored.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)",
                                               org, booking)
                await restored.execute(undo, org, booking)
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
                WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", org, booking, original_calendar_receipt)
            if renewed:
                assert not await restored.fetchval("""SELECT EXISTS(SELECT FROM c24_private.booking_calendar_dispositions
                    WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3)""", org, booking, calendar_receipt)
                assert not await restored.fetchval("""SELECT EXISTS(SELECT FROM c24_private.booking_stripe_deposit_dispositions
                    WHERE organization_id=$1 AND booking_id=$2 AND approval_id=$3)""", org, booking, new_accounting_approval)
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
        if renewed:
            # The pinned decision remains authoritative even for a clone
            # whose physical erasure has already been replayed successfully.
            await revoke_accounting_approval()
            await pg_pool.execute("""UPDATE c24_private.booking_calendar_dispositions SET revoked_at=clock_timestamp()
                WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", org, booking, calendar_receipt)
            revoked_pin, revoked_decision = await refresh_dependency_decisions(5, pin)
            assert revoked_decision["stripe_deposit"]["revoked_at"] is not None
            assert revoked_decision["calendar"]["revoked_at"] is not None
            with pytest.raises(RestoreBlocked, match="current evidence"):
                await replay_primary_published_erasures(restored, authority, store, **replay_args)
            assert await _deposit_facts(restored, org, booking) == deposit

            checkpoint_sha = await pg_pool.fetchval("""SELECT checkpoint_sha256
                FROM ordinary_booking_purge_bindings WHERE organization_id=$1 AND booking_id=$2""", org, booking)
            reauthorize = """SELECT public.ordinary_reauthorize_purged_booking_dependency(
                $1,$2,$3,$4,$5,$6,$7,'synthetic:reviewed-recovery',clock_timestamp()+interval '1 day')"""
            later_decisions = {}
            for provider, fact_field in (("calendar", "verification_sha256"), ("stripe_deposit", "fact_sha256")):
                previous, decision_id = revoked_decision[provider], uuid4()
                args = (org, booking, checkpoint_sha, provider,
                        previous["decision_sha256"], previous[fact_field], decision_id)
                for altered in (
                    (uuid4(), *args[1:]),
                    (*args[:2], "0" * 64, *args[3:]),
                    (*args[:4], "0" * 64, *args[5:]),
                    (*args[:5], "0" * 64, args[6]),
                ):
                    assert not await pg_pool.fetchval(reauthorize, *altered)
                if provider == "stripe_deposit":
                    async with pg_pool.acquire() as conn:
                        with pytest.raises(RuntimeError, match="synthetic ledger rollback"):
                            async with conn.transaction():
                                await conn.execute("""UPDATE processed_stripe_events
                                    SET processed_at=processed_at+interval '1 second'
                                    WHERE organization_id=$1 AND event_id=$2""", org, deposit["event_id"])
                                assert not await conn.fetchval(reauthorize, *args)
                                raise RuntimeError("synthetic ledger rollback")
                assert not await restored.fetchval(reauthorize, *args)
                assert await pg_pool.fetchval(reauthorize, *args)
                assert not await pg_pool.fetchval(reauthorize, *args)
                later_decisions[provider] = str(decision_id)
            assert not await CalendarQueue(pg_pool).claim(organization_id=org, booking_id=booking)
            assert await _deposit_facts(pg_pool, org, booking) == deposit
            _, later = await refresh_dependency_decisions(6, revoked_pin)
            assert later["calendar"]["receipt_id"] == later_decisions["calendar"]
            assert later["calendar"]["verification_receipt_id"] == str(original_calendar_receipt)
            assert later["stripe_deposit"]["approval_id"] == later_decisions["stripe_deposit"]
            assert later["stripe_deposit"]["fact_sha256"] == revoked_decision["stripe_deposit"]["fact_sha256"]

            # Restore the original bytes a second time so the new authorization
            # is tested on an untouched old image, as well as on retry.
            fresh_db = "melpis_c24_restore_dst_" + uuid4().hex[:12]
            fresh = await restore_original_image(fresh_db)
            try:
                assert await fresh.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)",
                                            org, booking)
                fresh_args = dict(replay_args, quarantine_database=fresh_db)
                for _ in range(2):
                    result = await replay_primary_published_erasures(fresh, authority, store, **fresh_args)
                    assert result["traffic_authorized"] is False
                assert not await fresh.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)",
                                                org, booking)
                assert await _deposit_facts(fresh, org, booking) == deposit
                assert await fresh.fetchval("""SELECT verified_at IS NOT NULL FROM c24_private.booking_calendar_dispositions
                    WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", org, booking, original_calendar_receipt)
            finally:
                await fresh.close()
                await _docker("exec", container, "dropdb", "-U", principal, fresh_db)
    finally:
        await restored.close()
        await _docker("exec", container, "dropdb", "-U", principal, restored_db)
