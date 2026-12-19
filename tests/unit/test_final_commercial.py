"""Offline checks for dispatch denial and tenant-specific spend limits."""
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.core.provider_accounting import ProviderAccountingContext, ProviderAccountingError
from src.core.provider_budget import SpendDenied, reserve_dispatch


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stop", "unknown", "bounded"])
async def test_no_route_cannot_dispatch_under_restricted_mode(monkeypatch, mode):
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", mode)
    context = MagicMock(assert_http_admission=MagicMock())
    context.organization_id = uuid4()
    context._paid_test = None
    context._recheck_scope_and_billing = AsyncMock()
    context._append_evidence = AsyncMock()
    conn = context.pool.acquire.return_value.__aenter__.return_value
    conn.transaction = MagicMock()
    conn.fetchval = AsyncMock(return_value=context.organization_id)
    conn.fetchrow = AsyncMock()
    attempt = MagicMock(route_sha256=None)
    with pytest.raises(ProviderAccountingError):
        await ProviderAccountingContext.mark_dispatching(context, attempt)
    conn.fetchrow.assert_not_awaited()
    context._append_evidence.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", "tenant"])
@pytest.mark.parametrize("amount", [None, "0", "NaN", "0.009"])
async def test_budget_requires_both_caps_to_cover_full_hold(monkeypatch, scope, amount):
    org = uuid4()
    keys = {"global": "MELPIS_AI_GLOBAL_USD", "tenant": "MELPIS_AI_TENANT_USD_" + org.hex.upper()}
    for key in keys.values():
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("MELPIS_AI_TENANT_USD_" + uuid4().hex.upper(), "100")
    if amount is None:
        monkeypatch.delenv(keys[scope])
    else:
        monkeypatch.setenv(keys[scope], amount)
    conn = MagicMock()
    conn.is_in_transaction.return_value = True
    conn.fetchval = AsyncMock()
    route = dict(max_cost_usd="0.01", reserved_cost_usd="0.0025",
                 model="synthetic", upstream="synthetic/eu")
    with pytest.raises(SpendDenied):
        await reserve_dispatch(conn, org, uuid4(), route)
    conn.fetchval.assert_not_awaited()
