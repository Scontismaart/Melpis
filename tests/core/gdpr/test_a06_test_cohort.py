"""Synthetic rehearsal only. Never resolve a real cohort from a row count."""
import hashlib
from pathlib import Path
from uuid import uuid4

import pytest

from tests.core.test_quota_reservation_lifecycle import _organization

INVENTORY = Path("scripts/a06_review_test_cohort.sql").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.migration_limit(115)
async def test_exact_review_and_atomic_release_on_synthetic_sql115(pg_pool):
    org = (await _organization(pg_pool, used=3))["id"]
    other = (await _organization(pg_pool))["id"]
    cohort = sorted(uuid4() for _ in range(42))
    expected = hashlib.sha256(",".join(f"{org}/{key}" for key in cohort).encode()).hexdigest()
    controls = [(org, uuid4()), (other, uuid4())]
    await pg_pool.executemany("""
        INSERT INTO bookings(organization_id,id,nome_cliente,telefono,data,ora,coperti,stato)
        VALUES($1,$2,'Synthetic','','2026-10-01','10:00',1,'completata')
    """, [(org, key) for key in cohort] + controls)
    await pg_pool.execute("""
        INSERT INTO booking_provenance_quarantine
            (organization_id,booking_id,review_reference,reason_code,reviewed_at,review_due_at)
        SELECT $1,id,'synthetic-inventory','historical_provenance_unverified',
               now()-interval '1 day',now()+interval '1 day' FROM unnest($2::uuid[]) AS u(id)
    """, org, cohort)

    async def rehearse(*, abort=False):
        async with pg_pool.acquire() as conn, conn.transaction(isolation="read_committed"):
            counts = dict(await conn.fetchrow(INVENTORY))
            assert counts.pop("pair_digest") == expected
            assert counts.pop("organizations") == 1
            assert counts.pop("enrolled") == 42
            if counts["released"] == 42 and counts["present"] == 0:
                return False
            assert counts.pop("present") == 42
            assert not any(counts.values()), counts
            await conn.execute("""
                INSERT INTO booking_provenance_quarantine_releases
                    (organization_id,booking_id,review_reference,reviewed_at)
                SELECT $1,id,'synthetic-disposition',clock_timestamp() FROM unnest($2::uuid[]) AS u(id)
            """, org, cohort)
            removed = await conn.fetch("""
                DELETE FROM bookings WHERE organization_id=$1 AND id=ANY($2::uuid[]) RETURNING id
            """, org, cohort)
            assert sorted(row["id"] for row in removed) == cohort
            if abort:
                raise RuntimeError("interrupted synthetic cleanup")
            return True

    async with pg_pool.acquire() as conn, conn.transaction(readonly=True):
        assert (await conn.fetchrow(INVENTORY))["pair_digest"] == expected
    with pytest.raises(RuntimeError, match="interrupted synthetic"):
        await rehearse(abort=True)
    assert (await pg_pool.fetchrow(INVENTORY))["released"] == 0
    assert await rehearse()
    assert not await rehearse()
    assert {tuple(row) for row in await pg_pool.fetch("SELECT organization_id,id FROM bookings")} == set(controls)
    assert await pg_pool.fetchval("SELECT messages_used_this_period FROM organizations WHERE id=$1", org) == 3
