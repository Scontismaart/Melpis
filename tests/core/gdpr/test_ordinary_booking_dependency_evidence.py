"""A2 on synthetic PostgreSQL and a simulated Calendar provider."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import asyncpg
import pytest

from src.core.billing.webhook_handler import handle_stripe_webhook
from src.core.calendar.lifecycle import CalendarLifecycle
from src.core.calendar.repository import CalendarQueue
from src.core.calendar.service import GoogleCalendarService, event_id_for
from tests.core.calendar.test_calendar_lifecycle_postgres import (
    _connect_calendar,
    _set_authority,
)
from tests.core.gdpr.test_ordinary_booking_retention_plan import _candidate, _plan

pytestmark = pytest.mark.asyncio


async def apply_verified_plan(conn, env, booking, plan):
    # The signed-journal wrapper authenticates the inventory in the combined
    # restore tests. Exercise here the exact SQL consumer it calls.
    candidate = {**plan, "preimages": {"synthetic-backup": "a" * 64}}
    return await conn.fetchval(
        "SELECT public.ordinary_apply_linked_booking_retention($1,$2,$3::jsonb,$4,$5,$6)",
        env.org, booking, json.dumps(candidate), "b" * 64, 1, "c" * 64,
    )


async def test_a06_forward_migrations_reapply_without_relaxing_private_evidence_acl(pg_pool):
    root = Path(__file__).resolve().parents[3] / "src/core/db/migrations"
    async with pg_pool.acquire() as conn:
        for version in (118, 119, 120, 121):
            migration, = root.glob(f"{version}_*.sql")
            await conn.execute(migration.read_text(encoding="utf-8"))
        for role in ("anon", "authenticated", "service_role", "melpis_c24_retention", "melpis_c24_booking_worker"):
            for name in ("booking_calendar_dispositions", "booking_stripe_deposit_evidence",
                         "booking_stripe_deposit_dispositions", "booking_dependency_replay_bindings"):
                assert not await conn.fetchval(
                    "SELECT has_table_privilege($1,$2,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')",
                    role, f"c24_private.{name}",
                )
            for signature in (
                "ordinary_booking_dependency_authority(uuid,uuid)",
                "ordinary_reauthorize_purged_booking_dependency(uuid,uuid,text,text,text,text,uuid,text,timestamptz)",
                "ordinary_linked_booking_backup_preimage(uuid,uuid,jsonb,jsonb)",
                "ordinary_apply_linked_booking_backup_retention(uuid,uuid,jsonb,text,bigint,text,text,jsonb)",
            ):
                assert not await conn.fetchval("SELECT has_function_privilege($1,$2,'EXECUTE')", role, signature)


def payment_event(env, booking, *, event_id="evt_synthetic_deposit", amount=1200):
    return {"id": event_id, "type": "checkout.session.completed", "created": 1700000000,
            "data": {"object": {"id": "cs_test_a06", "mode": "payment",
                                "payment_intent": "pi_test_a06", "payment_status": "paid",
                                "amount_total": amount, "currency": "eur",
                                "metadata": {"booking_id": str(booking), "organization_id": str(env.org)}}}}


async def test_verified_deposit_purge_preserves_financial_reconciliation(pg_pool, repo, other_org):
    env, booking, _ = await _candidate(pg_pool)
    await pg_pool.execute("""UPDATE bookings SET richiede_deposito=true,payment_status='pending',
        deposit_amount_minor=1200,deposit_currency='eur',deposit_session_id='cs_test_a06'
        WHERE organization_id=$1 AND id=$2""", env.org, booking)
    assert await handle_stripe_webhook(payment_event(env, booking, amount=1), repo, 7) is None
    assert await pg_pool.fetchval("SELECT count(*) FROM c24_private.booking_stripe_deposit_evidence") == 0
    result = await handle_stripe_webhook(payment_event(env, booking), repo, 7)
    assert result["action"] == "deposit_paid"
    evidence = await pg_pool.fetchrow("""SELECT * FROM c24_private.booking_stripe_deposit_evidence
        WHERE organization_id=$1 AND booking_id=$2""", env.org, booking)
    assert tuple(evidence[field] for field in ("event_id", "session_id", "payment_intent_id", "amount_minor", "currency")) == (
        "evt_synthetic_deposit", "cs_test_a06", "pi_test_a06", 1200, "eur",
    )
    assert not await pg_pool.fetchval("""SELECT public.ordinary_stripe_deposit_matches(
        $1,$2,'cs_test_a06','pi_test_a06',1200,'eur')""", other_org["id"], booking)
    assert await _plan(pg_pool, env.org, booking) is None
    approve = """SELECT public.ordinary_authorize_stripe_deposit_retention(
        $1,$2,$3,$4,'synthetic:finance-review',clock_timestamp()+interval '1 day')"""
    first = uuid4()
    assert not await pg_pool.fetchval(approve, other_org["id"], booking, evidence["receipt_id"], first)
    assert await pg_pool.fetchval(approve, env.org, booking, evidence["receipt_id"], first)
    assert not await pg_pool.fetchval(approve, env.org, booking, evidence["receipt_id"], uuid4())
    await pg_pool.execute("""UPDATE c24_private.booking_stripe_deposit_dispositions SET revoked_at=clock_timestamp()
        WHERE organization_id=$1 AND booking_id=$2 AND approval_id=$3""", env.org, booking, first)
    assert await _plan(pg_pool, env.org, booking) is None
    assert await pg_pool.fetchval(approve, env.org, booking, evidence["receipt_id"], uuid4())
    assert await pg_pool.fetchval("""SELECT count(*) FROM c24_private.booking_stripe_deposit_dispositions
        WHERE organization_id=$1 AND booking_id=$2""", env.org, booking) == 2
    plan = await _plan(pg_pool, env.org, booking)
    assert plan["dependencies"] == {"stripe_deposit": {"receipt_id": str(evidence["receipt_id"])}}
    async with pg_pool.acquire() as conn, conn.transaction():
        assert await apply_verified_plan(conn, env, booking, plan)
    assert not await pg_pool.fetchval("SELECT EXISTS(SELECT FROM bookings WHERE organization_id=$1 AND id=$2)", env.org, booking)
    assert evidence == await pg_pool.fetchrow("""SELECT * FROM c24_private.booking_stripe_deposit_evidence
        WHERE organization_id=$1 AND booking_id=$2""", env.org, booking)
    assert await pg_pool.fetchval("""SELECT count(*) FROM processed_stripe_events
        WHERE organization_id=$1 AND event_id='evt_synthetic_deposit'""", env.org) == 1
    duplicate = await handle_stripe_webhook(payment_event(env, booking), repo, 7)
    assert duplicate["action"] == "duplicate"
    assert await handle_stripe_webhook(payment_event(env, booking, event_id="evt_wrong", amount=2), repo, 7) is None
    assert await pg_pool.fetchval("""SELECT count(*) FROM processed_stripe_events
        WHERE organization_id=$1 AND event_id='evt_wrong'""", env.org) == 0


async def calendar_fixture(pg_pool):
    env, booking, _ = await _candidate(pg_pool)
    await _set_authority(pg_pool, env.org, "internal_calendar_sync")
    epoch = await _connect_calendar(pg_pool, env.org)
    event_id = event_id_for(env.org, booking)
    rev = await pg_pool.fetchval("""UPDATE bookings SET google_event_id=$3
        WHERE organization_id=$1 AND id=$2 RETURNING calendar_revision""", env.org, booking, event_id)
    await pg_pool.execute("""INSERT INTO external_booking_sync(id,organization_id,internal_booking_id,provider,
        idempotency_key,external_booking_id,sync_status,calendar_action,calendar_desired_revision,
        calendar_applied_revision,calendar_connection_epoch,calendar_id,calendar_dispatch_state,calendar_event_etag)
       VALUES(gen_random_uuid(),$1,$2,'google','synthetic-calendar',$3,'succeeded','upsert',$4,$4,$5,'primary','verified','etag')""",
                          env.org, booking, event_id, rev, epoch)
    receipt = uuid4()
    assert await _plan(pg_pool, env.org, booking) is None
    assert await pg_pool.fetchval("""SELECT public.ordinary_authorize_calendar_retention(
        $1,$2,$3,'synthetic:external-authorization',clock_timestamp()+interval '1 day')""",
                              env.org, booking, receipt)
    return env, booking, epoch, rev, event_id, receipt


def fake_calendar_service(pool, queue, observations):
    provider = Mock()
    provider.events.return_value.delete.return_value.headers = {}
    service = SimpleNamespace(
        queue=queue, repo=SimpleNamespace(pool=pool), connection=SimpleNamespace(row=AsyncMock(return_value={})),
        _build_service=AsyncMock(return_value=provider), read_event=AsyncMock(side_effect=observations),
        owned=GoogleCalendarService.owned, execute=AsyncMock(),
    )
    return service, provider


async def test_calendar_receipt_exact_claim_and_purge(pg_pool, monkeypatch, other_org):
    env, booking, epoch, rev, event_id, receipt = await calendar_fixture(pg_pool)
    monkeypatch.setenv("GDPR_PROVIDER_ERASURE_EXECUTION_ENABLED", "true")
    queue = CalendarQueue(pg_pool)
    event = {"id": event_id, "status": "confirmed", "etag": "etag",
             "extendedProperties": {"private": {"organization_id": str(env.org), "booking_id": str(booking),
                                                "connection_epoch": str(epoch), "revision": str(rev)}}}
    service, provider = fake_calendar_service(pg_pool, queue, [event, None])
    claim, = await queue.claim(organization_id=env.org, booking_id=booking)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="cannot be detached"):
        await pg_pool.execute("""DELETE FROM external_booking_sync
            WHERE organization_id=$1 AND id=$2""", env.org, claim["id"])
    assert not await queue.retention_claim(dict(claim, calendar_lease_token=uuid4()))
    assert not await queue.retention_claim(dict(claim, organization_id=other_org["id"]))
    await CalendarLifecycle(service).run(claim)
    provider.events.return_value.delete.assert_called_once_with(calendarId="primary", eventId=event_id)
    service.execute.assert_awaited_once()
    plan = await _plan(pg_pool, env.org, booking)
    calendar = plan["dependencies"]["calendar"]
    assert (calendar["receipt_id"], calendar["epoch"], calendar["revision"]) == (str(receipt), str(epoch), rev)
    assert "primary" not in json.dumps(plan) and event_id not in json.dumps(plan)
    async with pg_pool.acquire() as conn, conn.transaction():
        assert await apply_verified_plan(conn, env, booking, plan)
    assert await pg_pool.fetchval("""SELECT verified_at IS NOT NULL FROM c24_private.booking_calendar_dispositions
        WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", env.org, booking, receipt)
    assert not await pg_pool.fetchval("""SELECT EXISTS(SELECT FROM external_booking_sync
        WHERE organization_id=$1 AND internal_booking_id=$2)""", env.org, booking)


@pytest.mark.parametrize("mode", ["revoked", "cancelled"])
async def test_calendar_revocation_or_tombstone_cannot_supply_receipt(pg_pool, monkeypatch, mode):
    env, booking, _, _, event_id, receipt = await calendar_fixture(pg_pool)
    monkeypatch.setenv("GDPR_PROVIDER_ERASURE_EXECUTION_ENABLED", "true")
    if mode == "revoked":
        await pg_pool.execute("""UPDATE c24_private.booking_calendar_dispositions SET revoked_at=clock_timestamp()
            WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", env.org, booking, receipt)
    queue = CalendarQueue(pg_pool)
    service, provider = fake_calendar_service(pg_pool, queue, [{"id": event_id, "status": "cancelled"}])
    claim, = await queue.claim(organization_id=env.org, booking_id=booking)
    await CalendarLifecycle(service).run(claim)
    provider.events.return_value.delete.assert_not_called()
    if mode == "revoked":
        service._build_service.assert_not_awaited()
    assert await _plan(pg_pool, env.org, booking) is None
    assert not await pg_pool.fetchval("""SELECT verified_at IS NOT NULL FROM c24_private.booking_calendar_dispositions
        WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", env.org, booking, receipt)


@pytest.mark.parametrize("can_renew", [True, False], ids=["not-sent", "possibly-sent"])
async def test_calendar_reapproval_is_append_only_and_requires_certain_dispatch(pg_pool, can_renew):
    env, booking, epoch, rev, _, prior = await calendar_fixture(pg_pool)
    queue = CalendarQueue(pg_pool)
    claim, = await queue.claim(organization_id=env.org, booking_id=booking)
    if not can_renew:
        assert await queue.dispatch(claim, "delete")
    await queue.fail(claim, "synthetic_pause", blocked=True, uncertain=not can_renew)
    await pg_pool.execute("""UPDATE c24_private.booking_calendar_dispositions SET revoked_at=clock_timestamp()
        WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", env.org, booking, prior)
    previous = await pg_pool.fetchrow("""SELECT * FROM c24_private.booking_calendar_dispositions
        WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", env.org, booking, prior)
    successor = uuid4()
    statement = """SELECT public.ordinary_authorize_calendar_retention(
        $1,$2,$3,'synthetic:reapproval',clock_timestamp()+interval '1 day')"""
    assert await pg_pool.fetchval(statement, env.org, booking, successor) is can_renew
    assert previous == await pg_pool.fetchrow("""SELECT * FROM c24_private.booking_calendar_dispositions
        WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", env.org, booking, prior)
    following = await pg_pool.fetchrow("""SELECT * FROM c24_private.booking_calendar_dispositions
        WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", env.org, booking, successor)
    if not can_renew:
        assert following is None
        return
    assert (following["connection_epoch"], following["revision"], following["supersedes_receipt_id"]) == (epoch, rev, prior)
    assert following["target_sha256"] == previous["target_sha256"]
    assert not await pg_pool.fetchval(statement, env.org, booking, uuid4())
    replacement, = await queue.claim(organization_id=env.org, booking_id=booking)
    assert replacement["calendar_retention_id"] == successor
    assert not await queue.retention_claim(claim)
    assert await queue.retention_claim(replacement)


@pytest.mark.parametrize("disconnected", [False, True], ids=["connected", "disconnected"])
async def test_verified_calendar_proof_can_be_reapproved_without_redispatch(pg_pool, monkeypatch, disconnected):
    env, booking, epoch, rev, event_id, prior = await calendar_fixture(pg_pool)
    monkeypatch.setenv("GDPR_PROVIDER_ERASURE_EXECUTION_ENABLED", "true")
    queue = CalendarQueue(pg_pool)
    event = {"id": event_id, "status": "confirmed", "etag": "etag",
             "extendedProperties": {"private": {"organization_id": str(env.org), "booking_id": str(booking),
                                                "connection_epoch": str(epoch), "revision": str(rev)}}}
    service, provider = fake_calendar_service(pg_pool, queue, [event, None])
    claim, = await queue.claim(organization_id=env.org, booking_id=booking)
    await CalendarLifecycle(service).run(claim)

    await pg_pool.execute("""UPDATE c24_private.booking_calendar_dispositions SET revoked_at=clock_timestamp()
        WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3""", env.org, booking, prior)
    if disconnected:
        await pg_pool.execute("""UPDATE google_calendar_credentials SET connection_epoch=gen_random_uuid(),
            connection_status='disconnected',sync_enabled=false WHERE organization_id=$1""", env.org)
    assert await _plan(pg_pool, env.org, booking) is None
    read_disposition = """SELECT * FROM c24_private.booking_calendar_dispositions
        WHERE organization_id=$1 AND booking_id=$2 AND receipt_id=$3"""
    previous = await pg_pool.fetchrow(read_disposition, env.org, booking, prior)
    assert previous["verified_at"] is not None
    successor = uuid4()
    assert await pg_pool.fetchval("""SELECT public.ordinary_authorize_calendar_retention(
        $1,$2,$3,'synthetic:verified-reapproval',clock_timestamp()+interval '1 day')""", env.org, booking, successor)
    assert previous == await pg_pool.fetchrow(read_disposition, env.org, booking, prior)
    current = await pg_pool.fetchrow(read_disposition, env.org, booking, successor)
    assert current["supersedes_receipt_id"] == prior
    assert current["verified_at"] == previous["verified_at"] < current["approved_at"]
    assert current["target_sha256"] == previous["target_sha256"]
    assert not await queue.claim(organization_id=env.org, booking_id=booking)
    provider.events.return_value.delete.assert_called_once()
    service.execute.assert_awaited_once()
    assert (await _plan(pg_pool, env.org, booking))["dependencies"]["calendar"]["receipt_id"] == str(successor)

    # The original receipt still protects its lineage after renewal.
    await pg_pool.execute("""INSERT INTO gdpr_retention_holds
        (organization_id,hold_id,category,scope,scope_id,reason_code,authority_reference,approved_by,approved_at,review_by)
        VALUES($1,$2,'technical_receipts','record',$3,'litigation','synthetic:hold','qa',
        clock_timestamp(),clock_timestamp()+interval '1 day')""", env.org, uuid4(), prior)
    assert await _plan(pg_pool, env.org, booking) is None
