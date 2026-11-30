"""Exercise linked retention after the real private worker produces its copies."""

import json
from uuid import uuid4

import asyncpg
import pytest

from src.core.bookings.booking_mutation_contract import BookingMutation, apply_booking_mutation
from src.core.db.repositories.booking_conversation_repo import BookingConversationRepository
from src.core.inbound.service import InboundProcessingService
from tests.core.bookings.test_a05_private_worker_postgres import CATALOGS, _commit_synthetic_a04, _setup
from tests.core.bookings.test_allocation_engine_postgres import Environment
from tests.core.gdpr.test_ordinary_booking_completion_evidence import _approve
from tests.core.gdpr.test_ordinary_booking_retention_plan import _plan


@pytest.mark.asyncio
async def test_linked_worker_booking_purges_only_its_verified_confirmation(pg_pool, private_worker_pool, monkeypatch):
    org, _ = await _setup(pg_pool, capacity=4)
    day = await pg_pool.fetchval("SELECT (now() AT TIME ZONE 'Europe/Rome')::date + 10")
    text = f"Vorrei prenotare un tavolo per 2 persone il {day.isoformat()} alle 19:00, mi chiamo Mario Rossi"
    monkeypatch.setenv("C24_PRIVATE_BOOKING_WORKER_ENABLED", "true")
    message, canonical, _ = await _commit_synthetic_a04(pg_pool, org, text, day=day)
    await BookingConversationRepository(pg_pool).apply_worker_source(org, message["conversation_id"], message["id"])
    inbound = InboundProcessingService.__new__(InboundProcessingService)
    inbound.private_booking_pool = private_worker_pool
    inbound.private_booking_application_pool = pg_pool
    assert not (await inbound._apply_committed_booking(org, message, {}, canonical)).requires_staff

    async with pg_pool.acquire() as conn, conn.transaction():
        booking = await conn.fetchval("SELECT id FROM bookings WHERE organization_id=$1", org)
        outbox = await conn.fetchrow("""SELECT id,outbound_message_id FROM booking_confirmation_outbox
            WHERE organization_id=$1 AND booking_id=$2""", org, booking)
        capability = await conn.fetchval("""SELECT capability_id FROM c24_private.worker_capabilities
            WHERE organization_id=$1 AND booking_id=$2 AND completed_at IS NOT NULL AND payload IS NULL""",
            org, booking)
        worker = await conn.fetchrow("""SELECT request_id,service_message_id FROM booking_allocation_requests
            WHERE organization_id=$1 AND booking_id=$2 AND actor_kind='inbound_worker'
              AND action='allocate' AND outcome='allocated'""", org, booking)
        assert worker["service_message_id"] == message["id"] and capability is not None
        # Synthetic effects of a completed delivery only, with no provider calls.
        await conn.execute("UPDATE messages SET status='handled',handling_type='ai_handled' WHERE organization_id=$1 AND id=$2",
                           org, message["id"])
        await conn.execute("UPDATE messages SET status='delivered' WHERE organization_id=$1 AND id=$2",
                           org, outbox["outbound_message_id"])
        await conn.execute("""UPDATE booking_confirmation_outbox SET status='scheduled',scheduled_at=now()
            WHERE organization_id=$1 AND id=$2""", org, outbox["id"])
        owner = await conn.fetchrow("""SELECT p.id,p.auth_user_id FROM user_profiles p
            JOIN organization_memberships m ON m.user_id=p.id WHERE m.organization_id=$1 AND m.ruolo='owner'""", org)
        revision = await conn.fetchval("SELECT max(revision) FROM booking_catalog_publications WHERE organization_id=$1", org)

    env = Environment(pg_pool, org, owner["auth_user_id"], owner["id"], CATALOGS["ristorante"])
    env.revision = revision
    past_day = "2024-01-10"
    shift = env.request(booking, action="replace", allocation_revision=1,
                        appointment_date=past_day, appointment_time="19:00", party_size=2)
    command = BookingMutation("reschedule", "", "", "", past_day, "19:00", 2)
    assert (await apply_booking_mutation(pg_pool, org, env.auth, shift, mutation=command))["outcome"] == "replaced"
    finish = env.request(booking, action="replace", allocation_revision=2,
                         appointment_date=past_day, appointment_time="19:00", party_size=2)
    assert (await apply_booking_mutation(
        pg_pool, org, env.auth, finish, mutation=BookingMutation("complete", "", "", ""),
    ))["outcome"] == "replaced"
    await _approve(pg_pool, org)

    async with pg_pool.acquire() as conn, conn.transaction():
        # Adjust the clock observations in the disposable fixture only. The
        # corresponding completion receipt stays paired with the same timestamp.
        await conn.execute("ALTER TABLE ordinary_booking_completion_evidence DISABLE TRIGGER ordinary_booking_completion_immutable")
        completion = await conn.fetchval("""UPDATE ordinary_booking_completion_evidence
            SET completed_at=clock_timestamp()-interval '12 months 1 day'
            WHERE organization_id=$1 AND booking_id=$2 RETURNING completed_at""", org, booking)
        assert completion is not None
        await conn.execute("ALTER TABLE ordinary_booking_completion_evidence ENABLE TRIGGER ordinary_booking_completion_immutable")
        await conn.execute("UPDATE bookings SET completata_at=$3 WHERE organization_id=$1 AND id=$2", org, booking, completion)
        await conn.execute("ALTER TABLE booking_allocation_requests DISABLE TRIGGER allocation_immutable")
        await conn.execute("""UPDATE booking_allocation_requests SET created_at=$3
            WHERE organization_id=$1 AND request_id=$2""", org, finish.request_id, completion)
        await conn.execute("ALTER TABLE booking_allocation_requests ENABLE TRIGGER allocation_immutable")
        await conn.execute("""UPDATE booking_worker_claims SET lease_until=clock_timestamp()
            WHERE organization_id=$1 AND message_id=$2""", org, message["id"])

    source = await pg_pool.fetchval("""SELECT ordinary_linked_booking_source($1,$2,b.source_message_id,
        b.id_conversazione::uuid,b.contact_id) FROM bookings b WHERE b.organization_id=$1 AND b.id=$2""", org, booking)
    assert source is not None
    assert await pg_pool.fetchval("SELECT ordinary_completed_booking_retention_eligible($1,$2)", org, booking)
    plan = await _plan(pg_pool, org, booking)
    assert plan is not None
    assert plan["source"]["outbound_ids"] == [str(outbox["outbound_message_id"])]
    assert plan["source"]["outbox_ids"] == [str(outbox["id"])]
    assert plan["source"]["capability_ids"] == [str(capability)]
    assert str(worker["request_id"]) in plan["request_ids"]
    assert plan["dependencies"] == {}
    before_ledger = await pg_pool.fetch(
        "SELECT to_jsonb(u)::text FROM usage_events u WHERE organization_id=$1 ORDER BY id", org,
    )
    before_quota = await pg_pool.fetchval("SELECT messages_used_this_period FROM organizations WHERE id=$1", org)

    # The signed coordinator has a separate encrypted-backup integration test.
    # This test exercises the same transactional sink for the worker subtype.
    async with pg_pool.acquire() as conn, conn.transaction():
        digest = await conn.fetchval("SELECT ordinary_linked_booking_preimage($1,$2,$3::jsonb)",
                                     org, booking, json.dumps(plan))
        plan["preimages"] = {"synthetic": digest}
        assert await conn.fetchval("""SELECT public.ordinary_apply_linked_booking_retention(
            $1,$2,$3::jsonb,$4,1,$5)""", org, booking, json.dumps(plan), "a" * 64, "b" * 64)

    assert await pg_pool.fetchval("SELECT count(*) FROM messages WHERE organization_id=$1 AND id=$2", org, message["id"]) == 1
    assert await pg_pool.fetchval("SELECT count(*) FROM messages WHERE organization_id=$1 AND id=$2",
                                  org, outbox["outbound_message_id"]) == 0
    assert await pg_pool.fetchval("SELECT count(*) FROM c24_private.worker_capabilities WHERE capability_id=$1", capability) == 0
    assert await pg_pool.fetchval("SELECT count(*) FROM booking_confirmation_outbox WHERE id=$1", outbox["id"]) == 0
    assert await pg_pool.fetch("SELECT to_jsonb(u)::text FROM usage_events u WHERE organization_id=$1 ORDER BY id", org) == before_ledger
    assert await pg_pool.fetchval("SELECT messages_used_this_period FROM organizations WHERE id=$1", org) == before_quota
    with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
        await pg_pool.execute("""INSERT INTO bookings(id,organization_id,nome_cliente,telefono,data,ora,coperti,stato,source_message_id)
            VALUES($1,$2,'Synthetic','','2024-01-10','19:00',2,'in_attesa',$3)""", uuid4(), org, str(message["id"]))
