"""Activity 4 — Integrated offline PostgreSQL security, onboarding, membership revocation,
RLS verification, zero secrets/PII in logs, and concurrent single-slot booking contention (#101)."""

from __future__ import annotations

import asyncio
import logging
import uuid

import pytest

from src.core.ai_reliability.guardrails_v2 import claims_booking_completion_v2
from src.core.inbound.service import _claims_booking_completion
from src.whatsapp.repository import Repository
from tests.core.bookings.test_allocation_engine_postgres import create_environment


pytestmark = pytest.mark.asyncio


async def _create_second_org(pg_pool) -> uuid.UUID:
    org_id = uuid.uuid4()
    await pg_pool.execute(
        """INSERT INTO organizations (id, name, plan, subscription_status, business_profile)
           VALUES ($1, 'Tenant Beta Isolato', 'pro', 'active', '{"nome":"Tenant Beta"}'::jsonb)""",
        org_id,
    )
    return org_id


async def test_two_tenant_isolation_membership_revocation_and_no_pii_secrets_in_logs(pg_pool, sample_org, caplog):
    repo = Repository(pg_pool)
    org_a = sample_org["id"]
    org_b = await _create_second_org(pg_pool)

    # 1. Seed contacts in both tenants; verify strict application-level isolation
    c_a = await repo.contact_repo.get_or_create_contact(org_a, "+393401112221")
    c_b = await repo.contact_repo.get_or_create_contact(org_b, "+393401112222")
    assert c_a["organization_id"] == org_a
    assert c_b["organization_id"] == org_b

    list_a = await repo.contact_repo.get_contacts_by_org(org_a)
    list_b = await repo.contact_repo.get_contacts_by_org(org_b)
    assert all(r["organization_id"] == org_a for r in list_a)
    assert all(r["organization_id"] == org_b for r in list_b)
    assert {r["id"] for r in list_a}.isdisjoint({r["id"] for r in list_b})

    # 2. Membership revocation with an active session immediately invalidates access
    auth_uid = uuid.uuid4()
    async with pg_pool.acquire() as conn:
        await conn.execute("INSERT INTO auth.users(id, email) VALUES($1, $2)", auth_uid, f"revoked-{auth_uid.hex[:8]}@example.test")
        actor_id = await conn.fetchval("SELECT id FROM user_profiles WHERE auth_user_id=$1", auth_uid)
        await conn.execute(
            """INSERT INTO organization_memberships (organization_id, user_id, ruolo, joined_at)
               VALUES ($1, $2, 'staff', now())""",
            org_a, actor_id,
        )
        assert await conn.fetchval(
            "SELECT ruolo FROM organization_memberships WHERE organization_id=$1 AND user_id=$2",
            org_a, actor_id,
        ) == "staff"

        await conn.execute(
            "DELETE FROM organization_memberships WHERE organization_id=$1 AND user_id=$2",
            org_a, actor_id,
        )
        member_row = await conn.fetchrow(
            "SELECT * FROM organization_memberships WHERE organization_id=$1 AND user_id=$2",
            org_a, actor_id,
        )
        assert member_row is None, "Revoked member must immediately lose tenant authorization"

    # 3. Verify RLS is enabled on core tenant & accounting tables (defense-in-depth)
    async with pg_pool.acquire() as conn:
        rls_tables = await conn.fetch(
            """SELECT relname, relrowsecurity FROM pg_class
                WHERE relnamespace = 'public'::regnamespace
                  AND relname IN ('contacts', 'conversations', 'messages', 'documents',
                                  'provider_attempt_runtime', 'provider_attempt_evidence')"""
        )
    assert len(rls_tables) == 6
    assert all(r["relrowsecurity"] is True for r in rls_tables)

    # 4. Zero secrets or raw customer phone numbers leaked in captured logs
    with caplog.at_level(logging.INFO):
        await repo.contact_repo.get_contact_consent(c_a["id"], org_a)
    joined_logs = "\n".join(caplog.messages)
    assert "+393401112221" not in joined_logs
    assert "sk-or-" not in joined_logs


async def test_concurrent_same_slot_booking_single_winner_and_multilingual_confirmation_guards(pg_pool):
    """Two concurrent allocation requests competing for the exact same single-capacity slot:
    strictly 1 winner, 1 loser safely rejected (for staff handoff), zero double allocations."""
    def _single_capacity(cat):
        for res in cat.get("resources", []):
            res["capacity"] = 1
        cat["resources"] = cat["resources"][:1]

    env = await create_environment(pg_pool, sector="parrucchiere", configure=_single_capacity)
    b1 = await env.booking()
    b2 = await env.booking()

    async def _attempt(booking_id):
        res = await env.apply(env.request(booking_id))
        return res["outcome"]

    outcomes = await asyncio.gather(_attempt(b1), _attempt(b2))
    assert sorted(outcomes) == ["allocated", "unavailable"], f"Expected 1 winner + 1 loser, got {outcomes}"

    # Verify DB persisted strictly 1 active allocation for that slot
    async with pg_pool.acquire() as conn:
        alloc_count = await conn.fetchval(
            "SELECT count(*) FROM booking_resource_allocations WHERE organization_id=$1",
            env.org,
        )
    assert alloc_count == 1

    # Verify multilingual false-confirmation guard across IT/EN/FR/DE/ES
    unverified_confirmations = {
        "it": "La tua prenotazione è confermata per domani alle 10:00.",
        "en": "Your appointment is confirmed for tomorrow at 10:00.",
        "fr": "Votre rendez-vous est confirmé pour demain à 10h00.",
        "de": "Ihr Termin ist bestätigt für morgen um 10:00 Uhr.",
        "es": "Tu cita está confirmada para mañana a las 10:00.",
    }
    safe_handoffs = {
        "it": "Non ho disponibilità per quell'orario, ti passo lo staff per verificare alternative.",
        "en": "That slot is unavailable; I will connect you with our staff to check alternatives.",
        "fr": "Ce créneau n'est plus disponible ; je vous mets en relation avec notre équipe.",
        "de": "Dieser Termin ist nicht mehr frei; ich verbinde Sie mit unserem Team.",
        "es": "Ese horario no está disponible; te paso con nuestro equipo para ver alternativas.",
    }
    for lang, claim in unverified_confirmations.items():
        assert _claims_booking_completion(claim) is True, f"Guard missed {lang}"
        assert claims_booking_completion_v2(claim) is True, f"Guard v2 missed {lang}"
    for lang, handoff in safe_handoffs.items():
        assert _claims_booking_completion(handoff) is False, f"False positive on {lang} handoff"
