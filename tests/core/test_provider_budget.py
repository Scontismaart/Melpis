"""Synthetic economics only. Does not grant OpenRouter access."""
import asyncio
import json
from uuid import uuid4

import pytest

from src.core.provider_budget import SpendDenied, reserve_dispatch


_ROUTE = dict(max_cost_usd="0.01", reserved_cost_usd="0.0025",
              model="synthetic", upstream="synthetic/eu")


def _cap(monkeypatch, org, amount):
    monkeypatch.setenv("MELPIS_AI_TENANT_USD_" + org.hex.upper(), amount)


async def _event(conn, org, attempt, kind, details):
    await conn.execute("""
        INSERT INTO provider_attempt_evidence
          (id, organization_id, attempt_id, worker_id, lease_epoch, event_type, details)
        VALUES(gen_random_uuid(), $1, $2, $2, 1, $3, $4::jsonb)
        """, org, attempt, kind, json.dumps(details))


async def _dispatch(pool, org, *, old=False):
    attempt = uuid4()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("""
            INSERT INTO usage_events(id,organization_id,event_type,quantity,metadata)
            VALUES($1,$2,'system.provider_attempt',1,'{}')
        """, attempt, org)
        data = await reserve_dispatch(conn, org, attempt, _ROUTE)
        if old:
            data["budget_month"] = "2020-01"
        await _event(conn, org, attempt, "dispatch_authorized", data)
    return org, attempt


async def _verify(conn, org, attempt):
    await conn.execute("""
        INSERT INTO provider_attempt_runtime
          (organization_id,attempt_id,lease_epoch,dispatch_state,generation_id)
        VALUES($1,$2,1,'verified','gen-synthetic')
    """, org, attempt)
    await _event(conn, org, attempt, "openrouter_generation_verified", {
        "provider_cost_usd": "0.001", "generation_id": "gen-synthetic",
        "model": "synthetic", "upstream": "synthetic/eu", "cost_currency": "USD",
    })


@pytest.mark.asyncio
async def test_global_atomic_budget_and_verified_settlement(pg_pool, sample_org, other_org, monkeypatch):
    left, right = sample_org["id"], other_org["id"]
    monkeypatch.setenv("MELPIS_AI_GLOBAL_USD", "0.011")
    for tenant in (left, right):
        _cap(monkeypatch, tenant, "0.0105")
    results = await asyncio.gather(_dispatch(pg_pool, left), _dispatch(pg_pool, right),
                                   return_exceptions=True)
    assert sum(isinstance(item, SpendDenied) for item in results) == 1, results
    org, attempt = next(item for item in results if isinstance(item, tuple))
    other = right if org == left else left
    async with pg_pool.acquire() as conn, conn.transaction():
        await _verify(conn, org, attempt)
    # A receipt without the finalization marker cannot free the reserve.
    with pytest.raises(SpendDenied):
        await _dispatch(pg_pool, other)
    async with pg_pool.acquire() as conn, conn.transaction():
        await _event(conn, org, attempt, "attempt_reconciled", {"source": "openrouter_generation_api"})
        with pytest.raises(SpendDenied):
            await reserve_dispatch(conn, org, attempt, _ROUTE)
    with pytest.raises(SpendDenied):
        await _dispatch(pg_pool, org)  # tenant cap
    await _dispatch(pg_pool, other)  # exact global cap
    with pytest.raises(SpendDenied):
        await _dispatch(pg_pool, other)


@pytest.mark.asyncio
async def test_prior_hold_and_disabled_limits(pg_pool, sample_org, monkeypatch):
    org = sample_org["id"]
    monkeypatch.setenv("MELPIS_AI_GLOBAL_USD", "0.01")
    with pytest.raises(SpendDenied):
        await _dispatch(pg_pool, org)
    _cap(monkeypatch, org, "1")
    for invalid in ("0", "NaN", "-1", "0.0099"):
        monkeypatch.setenv("MELPIS_AI_GLOBAL_USD", invalid)
        with pytest.raises(SpendDenied):
            await _dispatch(pg_pool, org)
    monkeypatch.setenv("MELPIS_AI_GLOBAL_USD", "0.01")
    async with pg_pool.acquire() as conn, conn.transaction():
        await conn.execute("SET LOCAL ROLE authenticated")
        with pytest.raises(SpendDenied):
            await reserve_dispatch(conn, org, uuid4(), _ROUTE)
    _, attempt = await _dispatch(pg_pool, org, old=True)
    with pytest.raises(SpendDenied):
        await _dispatch(pg_pool, org)
    async with pg_pool.acquire() as conn, conn.transaction():
        await _verify(conn, org, attempt)
        await _event(conn, org, attempt, "attempt_reconciled", {"source": "openrouter_generation_api"})
    await _dispatch(pg_pool, org)
