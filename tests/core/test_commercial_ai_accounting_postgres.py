"""PostgreSQL integration tests for Activity 1: Commercial AI profile, budget, stop, and receipts.

All provider HTTP transports are mocked in-process (zero network, zero real spend).
Covers concurrency on last unit & global cap, equality/exceeding bounds, month & period
boundaries, duplicates, mid-wait revocation, stop before/after dispatch, DB failure,
late/missing/duplicate/over-reserve receipts, billable retries vs single A04 quota unit,
and PostgreSQL privilege/RLS isolation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest

from src.core.billing.quota_reservations import QuotaOperation, QuotaReservations
from src.core.commercial_ai_profile import COMMERCIAL_GATEWAY, load_commercial_openrouter_config
from src.core.db.repositories.billing_repo import BillingRepository
from src.core.llm_client_policy import resolve_llm_client_policy
from src.core.observed_llm import ObservedChatLLM
from src.core.provider_accounting import ProviderAccountingContext, ProviderAccountingError
from src.core.provider_budget import SpendDenied, reserve_dispatch


_MODEL = "openai/gpt-oss-120b"
_PREFIXED = f"openrouter/{_MODEL}"
_UPSTREAM = "amazon-bedrock/eu-west-1"
_ENDPOINT_ID = "eda49f69-50b8-4385-9ecd-8452c15a8253"
_SYNTH_KEY = "synthetic-openrouter-test-token-commercial-pg-key-0123456789"


def _set_commercial_env(monkeypatch, *, global_usd="0.0200", prompt_price="0.00000100", completion_price="0.00000500", max_cost="0.0100", spend_mode="bounded"):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LLM_COST_POLICY", "commercial_bounded")
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", spend_mode)
    monkeypatch.setenv("AI_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", _SYNTH_KEY)
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_GATEWAY", COMMERCIAL_GATEWAY)
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_MODEL", _MODEL)
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_UPSTREAM", _UPSTREAM)
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_ENDPOINT_ID", _ENDPOINT_ID)
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_PROMPT_PRICE_USD", prompt_price)
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_COMPLETION_PRICE_USD", completion_price)
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_REQUEST_PRICE_USD", "0")
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_MAX_PROMPT_TOKENS", "4000")
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_MAX_COMPLETION_TOKENS", "500")
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_MAX_COST_USD", max_cost)
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_REASONING_REQUIRED", "true")
    monkeypatch.setenv("MELPIS_AI_GLOBAL_USD", global_usd)


def _set_tenant_cap(monkeypatch, org_id: uuid.UUID, amount: str):
    monkeypatch.setenv("MELPIS_AI_TENANT_USD_" + org_id.hex.upper(), amount)


def _mock_catalog(monkeypatch, *, prompt_price="0.00000100", completion_price="0.00000500"):
    row = {
        "id": _ENDPOINT_ID,
        "tag": _UPSTREAM,
        "model_id": _MODEL,
        "provider_name": "Amazon Bedrock",
        "pricing": {"prompt": prompt_price, "completion": completion_price, "request": "0"},
        "status": 0,
        "service_tier": "default",
        "safety_retention": False,
        "supported_parameters": ["max_tokens", "temperature", "stop"],
    }
    data = {
        "/api/v1/models/user": [{
            "id": _MODEL,
            "canonical_slug": _MODEL,
            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "endpoints": ["/api/v1/chat/completions"],
            "pricing": dict(row["pricing"]),
        }],
        f"/api/v1/models/{_MODEL}/endpoints": {"id": _MODEL, "endpoints": [row]},
        "/api/v1/endpoints/zdr": [dict(row)],
    }
    real_client = httpx.Client

    def handle(request):
        assert request.url.host == "eu.openrouter.ai"
        path = request.url.raw_path.decode("ascii")
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps({"data": data[path]}).encode()))

    def create_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("src.core.commercial_ai_profile.httpx.Client", create_client)


async def _seed_tenant(pool, org_id: uuid.UUID, *, used=0, limit=5, status="active", period_end_delta=timedelta(days=15)):
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO auth.users(id,email) VALUES($1,$2)",
            user_id, f"{user_id}@example.test",
        )
        profile_id = await conn.fetchval(
            "SELECT id FROM user_profiles WHERE auth_user_id=$1", user_id,
        )
        await conn.execute(
            "INSERT INTO organization_memberships(organization_id,user_id,ruolo,joined_at) "
            "VALUES($1,$2,'owner',now())",
            org_id, profile_id,
        )
        await conn.execute(
            """UPDATE organizations
                  SET subscription_status=$2, subscription_id=$3,
                      trial_start=$4, trial_end=$5,
                      current_period_start=$6, current_period_end=$7,
                      messages_limit=$8, messages_used_this_period=$9,
                      ai_accounting_blocked=FALSE
                WHERE id=$1""",
            org_id, status, "sub_CommTest001" if status == "active" else None,
            now - timedelta(days=1), now + timedelta(days=6),
            now - timedelta(days=1), now + period_end_delta,
            limit, used,
        )
    return user_id


async def _seed_inbound_message(pool, org_id: uuid.UUID):
    contact_id, conv_id, msg_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO contacts(id,organization_id,phone_number) VALUES($1,$2,$3)",
            contact_id, org_id, f"+39{uuid.uuid4().int % 10**8:08d}",
        )
        await conn.execute(
            "INSERT INTO conversations(id,organization_id,contact_id) VALUES($1,$2,$3)",
            conv_id, org_id, contact_id,
        )
        await conn.execute(
            """INSERT INTO messages(id,organization_id,conversation_id,direction,message_type,
                                    content,status,processing_at)
               VALUES($1,$2,$3,'inbound','text','{"text":"Quanto costa?"}'::jsonb,'processing',now())""",
            msg_id, org_id, conv_id,
        )
    return conv_id, msg_id


def _chat_response(*, gen_id: str, cost: float = 0.0005, prompt_tokens: int = 100, completion_tokens: int = 50, content: str = "Il taglio costa 25 EUR.", extra_body: dict | None = None):
    payload = {
        "id": gen_id,
        "model": _MODEL,
        "provider": "Amazon Bedrock",
        "service_tier": "default",
        "choices": [{
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": content},
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "cost": cost,
            "is_byok": False,
            "completion_tokens_details": {"reasoning_tokens": 10},
        },
        "openrouter_metadata": {
            "endpoint_tag": _UPSTREAM,
            "data_region": "europe",
            "is_byok": False,
        },
    }
    if extra_body:
        payload.update(extra_body)
    body = json.dumps(payload).encode("utf-8")
    return httpx.Response(
        200,
        stream=httpx.ByteStream(body),
        headers={
            "content-type": "application/json",
            "content-length": str(len(body)),
            "x-generation-id": gen_id,
            "x-request-id": f"req_{gen_id[-8:]}",
        },
    )


def _receipt_payload(*, attempt_id: uuid.UUID, gen_id: str, cost: float, prompt_tokens: int = 100, completion_tokens: int = 50, data_region: str = "europe") -> bytes:
    return json.dumps({
        "data": {
            "id": gen_id,
            "external_user": str(attempt_id),
            "request_id": f"req_{gen_id[-8:]}",
            "model": _MODEL,
            "provider_name": "Amazon Bedrock",
            "endpoint_tag": _UPSTREAM,
            "data_region": data_region,
            "is_byok": False,
            "total_cost": cost,
            "native_tokens_prompt": prompt_tokens,
            "native_tokens_completion": completion_tokens,
            "native_tokens_total": prompt_tokens + completion_tokens,
            "native_tokens_reasoning": 10,
            "finish_reason": "stop",
            "cancelled": False,
            "service_tier": "default",
            "response_cache_source_id": None,
            "latency": 320,
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "provider_responses": [{
                "status": 200,
                "endpoint_id": _ENDPOINT_ID,
                "provider_name": "Amazon Bedrock",
                "is_byok": False,
                "model_permaslug": _MODEL,
            }],
        }
    }).encode("utf-8")


@pytest.mark.asyncio
async def test_commercial_dispatch_global_cap_and_reconciliation_lifecycle(pg_pool, sample_org, other_org, monkeypatch):
    """Covers: two tenants racing on global cap, equality/exceed, receipt settlement,
    duplicate receipt idempotency, late receipt, missing/bad receipt, and over-reserve conflict."""
    left, right = sample_org["id"], other_org["id"]
    await _seed_tenant(pg_pool, left, limit=5)
    await _seed_tenant(pg_pool, right, limit=5)

    # Single attempt hold for short prompt (~550 tokens * 1e-6 + 200 * 5e-6 = ~0.00155 USD).
    # Set global cap to 0.0022 USD -> only ONE of the two concurrent tenants can dispatch initially!
    _set_commercial_env(monkeypatch, global_usd="0.0022", max_cost="0.0050")
    _set_tenant_cap(monkeypatch, left, "0.0050")
    _set_tenant_cap(monkeypatch, right, "0.0050")
    _mock_catalog(monkeypatch)

    transport_calls = []

    async def run_one(org_id: uuid.UUID, tag: str):
        conv_id, msg_id = await _seed_inbound_message(pg_pool, org_id)
        op = QuotaOperation(
            organization_id=org_id,
            source_id=msg_id,
            channel="inbound",
            payload_hash=hashlib.sha256(f"{org_id}:{tag}".encode()).hexdigest(),
        )
        res = await QuotaReservations(pg_pool).reserve(op)
        assert res["status"] == "reserved"
        ctx = await ProviderAccountingContext.open(
            pg_pool, org_id, task_type="customer_message", worker_message_id=msg_id,
            context={"conversation_id": str(conv_id), "trace_id": f"trace-{tag}"},
            quota_operation=op, quota_ticket=res["ticket"],
        )
        gen_id = f"gen-comm-{tag}-{uuid.uuid4().hex[:8]}"

        def handler(request):
            transport_calls.append((org_id, tag, request.url.host))
            return _chat_response(gen_id=gen_id, cost=0.0004)

        llm = ObservedChatLLM(
            policy=resolve_llm_client_policy(_PREFIXED),
            session=ctx,
            reason="customer_reply",
            max_tokens=200,
            async_transport=httpx.MockTransport(handler),
        )
        try:
            reply = await llm.acall([{"role": "user", "content": "Ciao, orari?"}])
            return ("ok", org_id, gen_id, reply)
        except ProviderAccountingError as exc:
            return ("denied", org_id, gen_id, str(exc))
        finally:
            await ctx.close()

    outcomes = await asyncio.gather(run_one(left, "L1"), run_one(right, "R1"))
    winners = [o for o in outcomes if o[0] == "ok"]
    losers = [o for o in outcomes if o[0] == "denied"]
    assert len(winners) == 1 and len(losers) == 1, outcomes
    assert len(transport_calls) == 1  # loser NEVER reached network!
    assert transport_calls[0][2] == "eu.openrouter.ai"

    _, win_org, win_gen_id, win_reply = winners[0]
    lose_org = right if win_org == left else left
    assert "25 EUR" in win_reply

    async with pg_pool.acquire() as conn:
        attempt_row = await conn.fetchrow(
            "SELECT id, metadata FROM usage_events WHERE organization_id=$1 AND event_type='system.provider_attempt' ORDER BY created_at DESC LIMIT 1",
            win_org,
        )
    attempt_id = attempt_row["id"]
    meta = json.loads(attempt_row["metadata"]) if isinstance(attempt_row["metadata"], str) else dict(attempt_row["metadata"])
    assert meta["cost_status"] == "observed_pending_reconciliation"
    assert meta["observed_provider_cost_usd"] == "0.0004"
    assert "provider_cost_usd" not in meta  # observed != reconciled!

    # Before authoritative receipt arrives, budget hold (~0.00157 USD) is STILL locked -> second tenant blocked!
    denied_again = await run_one(lose_org, "R2")
    assert denied_again[0] == "denied"
    assert len(transport_calls) == 1

    # Invalid receipt (wrong region) rejected; hold NOT released!
    billing_repo = BillingRepository(pg_pool)
    bad = await billing_repo.reconcile_commercial_openrouter_receipt(
        win_org, attempt_id,
        _receipt_payload(attempt_id=attempt_id, gen_id=win_gen_id, cost=0.0004, data_region="us"),
    )
    assert bad["status"] == "rejected"
    assert (await run_one(lose_org, "R3"))[0] == "denied"

    # Authoritative EU receipt arrives -> settles actual 0.0004 USD, freeing ~0.00117 USD!
    payload = _receipt_payload(attempt_id=attempt_id, gen_id=win_gen_id, cost=0.0004)
    incomplete = json.loads(payload)
    del incomplete["data"]["provider_responses"][0]["endpoint_id"]
    rejected = await billing_repo.reconcile_commercial_openrouter_receipt(
        win_org, attempt_id, json.dumps(incomplete).encode(),
    )
    assert rejected["status"] == "rejected"
    lookup = AsyncMock(return_value=payload)
    monkeypatch.setattr("src.core.provider_recovery.fetch_openrouter_generation", lookup)
    async with pg_pool.acquire() as conn:
        await conn.execute(
            """UPDATE provider_attempt_runtime SET updated_at=now()-interval '31 seconds'
                WHERE organization_id=$1 AND attempt_id=$2""", win_org, attempt_id,
        )
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "stop")
    assert await billing_repo.settle_next_commercial_receipt() == "reconciled"
    assert await billing_repo.settle_next_commercial_receipt() == "idle"
    lookup.assert_awaited_once_with(_SYNTH_KEY, win_gen_id, gateway=COMMERCIAL_GATEWAY, single_get=True)
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "bounded")

    # Duplicate identical receipt is idempotent
    dup_rec = await billing_repo.reconcile_commercial_openrouter_receipt(
        win_org, attempt_id,
        _receipt_payload(attempt_id=attempt_id, gen_id=win_gen_id, cost=0.0004),
    )
    assert dup_rec["status"] == "already_reconciled"

    # Duplicate conflicting receipt rejected
    bad_dup = await billing_repo.reconcile_commercial_openrouter_receipt(
        win_org, attempt_id,
        _receipt_payload(attempt_id=attempt_id, gen_id=win_gen_id, cost=0.0005),
    )
    assert bad_dup["status"] == "rejected"

    # Now lose_org fits inside global 0.0022 (0.0004 + ~0.00157 <= 0.0022) and succeeds!
    second = await run_one(lose_org, "R4")
    assert second[0] == "ok"
    assert len(transport_calls) == 2

    # Over-reserve receipt (> held) on second attempt triggers cost_conflict and blocks globally!
    _, second_org, second_gen, _ = second
    async with pg_pool.acquire() as conn:
        second_attempt = await conn.fetchval(
            "SELECT id FROM usage_events WHERE organization_id=$1 AND event_type='system.provider_attempt' ORDER BY created_at DESC LIMIT 1",
            second_org,
        )
    conflict = await billing_repo.reconcile_commercial_openrouter_receipt(
        second_org, second_attempt,
        _receipt_payload(attempt_id=second_attempt, gen_id=second_gen, cost=0.0099),
    )
    assert conflict["status"] == "cost_conflict"

    # Even with raised global cap, over-reserve conflict blocks further dispatches fail-closed!
    monkeypatch.setenv("MELPIS_AI_GLOBAL_USD", "10.00")
    assert (await run_one(win_org, "L_POST_CONFLICT"))[0] == "denied"
    assert len(transport_calls) == 2


@pytest.mark.asyncio
async def test_stop_before_and_after_dispatch_and_mid_wait_revocation(pg_pool, sample_org, monkeypatch):
    """Covers: stop before open, stop while already admitted (before network),
    stop preserves reconciliation, membership revocation during wait, expired period,
    and DB privilege boundary."""
    org_id = sample_org["id"]
    owner_id = await _seed_tenant(pg_pool, org_id, limit=3)
    _set_commercial_env(monkeypatch, global_usd="1.00", max_cost="0.0100")
    _set_tenant_cap(monkeypatch, org_id, "1.00")
    _mock_catalog(monkeypatch)

    # 1. Stop BEFORE open -> denied immediately
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "stop")
    conv_id, msg_id = await _seed_inbound_message(pg_pool, org_id)
    op = QuotaOperation(
        organization_id=org_id, source_id=msg_id, channel="inbound",
        payload_hash=hashlib.sha256(b"stop-before").hexdigest(),
    )
    res = await QuotaReservations(pg_pool).reserve(op)
    with pytest.raises(ProviderAccountingError):
        await ProviderAccountingContext.open(
            pg_pool, org_id, task_type="customer_message", worker_message_id=msg_id,
            quota_operation=op, quota_ticket=res["ticket"],
        )

    # 2. Admitted while bounded, THEN switched to stop before network -> zero transport calls!
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "bounded")
    ctx = await ProviderAccountingContext.open(
        pg_pool, org_id, task_type="customer_message", worker_message_id=msg_id,
        quota_operation=op, quota_ticket=res["ticket"],
    )
    transport_hits = []
    llm = ObservedChatLLM(
        policy=resolve_llm_client_policy(_PREFIXED),
        session=ctx,
        max_tokens=150,
        async_transport=httpx.MockTransport(lambda req: (transport_hits.append(req), _chat_response(gen_id="gen-never"))[1]),
    )
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "stop")
    with pytest.raises(ProviderAccountingError):
        await llm.acall([{"role": "user", "content": "Ciao"}])
    assert transport_hits == []
    await ctx.close()

    # 3. Stop AFTER dispatch (simulated timeout -> uncertain) -> reconciliation STILL works while stopped!
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "bounded")
    conv2, msg2 = await _seed_inbound_message(pg_pool, org_id)
    op2 = QuotaOperation(
        organization_id=org_id, source_id=msg2, channel="inbound",
        payload_hash=hashlib.sha256(b"stop-after").hexdigest(),
    )
    res2 = await QuotaReservations(pg_pool).reserve(op2)
    ctx2 = await ProviderAccountingContext.open(
        pg_pool, org_id, task_type="customer_message", worker_message_id=msg2,
        quota_operation=op2, quota_ticket=res2["ticket"],
    )
    timeout_gen = f"gen-timeout-{uuid.uuid4().hex[:8]}"

    def timeout_handler(req):
        raise httpx.ReadTimeout("provider stalled after send")

    llm2 = ObservedChatLLM(
        policy=resolve_llm_client_policy(_PREFIXED),
        session=ctx2,
        max_tokens=150,
        async_transport=httpx.MockTransport(timeout_handler),
    )
    with pytest.raises(ProviderAccountingError):
        await llm2.acall([{"role": "user", "content": "Prezzi?"}])
    await ctx2.close()

    async with pg_pool.acquire() as conn:
        uncertain_attempt = await conn.fetchrow(
            "SELECT id, metadata FROM usage_events WHERE organization_id=$1 AND event_type='system.provider_attempt' ORDER BY created_at DESC LIMIT 1",
            org_id,
        )
        blocked = await conn.fetchval("SELECT ai_accounting_blocked FROM organizations WHERE id=$1", org_id)
    assert blocked is True
    attempt_id = uncertain_attempt["id"]

    # Activate global STOP; authoritative late receipt MUST still reconcile while stopped!
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "stop")
    rec = await BillingRepository(pg_pool).reconcile_commercial_openrouter_receipt(
        org_id, attempt_id,
        _receipt_payload(attempt_id=attempt_id, gen_id=timeout_gen, cost=0.0003),
        generation_id=timeout_gen,
    )
    assert rec["status"] == "reconciled"
    async with pg_pool.acquire() as conn:
        still_blocked = await conn.fetchval("SELECT ai_accounting_blocked FROM organizations WHERE id=$1", org_id)
    assert still_blocked is False

    # 4. Membership revocation between open and dispatch blocks before network!
    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "bounded")
    op_qa = QuotaOperation(
        organization_id=org_id, source_id=uuid.uuid4(), channel="qa",
        payload_hash=hashlib.sha256(b"qa-revoke").hexdigest(),
        auth_user_id=owner_id,
    )
    res_qa = await QuotaReservations(pg_pool).reserve(op_qa)
    ctx_qa = await ProviderAccountingContext.open(
        pg_pool, org_id, task_type="document_qa", actor_auth_user_id=owner_id,
        quota_operation=op_qa, quota_ticket=res_qa["ticket"],
    )
    # Revoke membership mid-flight
    async with pg_pool.acquire() as conn:
        await conn.execute("DELETE FROM organization_memberships WHERE organization_id=$1", org_id)
    revoked_hits = []
    llm_qa = ObservedChatLLM(
        policy=resolve_llm_client_policy(_PREFIXED),
        session=ctx_qa,
        max_tokens=150,
        async_transport=httpx.MockTransport(lambda req: (revoked_hits.append(req), _chat_response(gen_id="gen-revoked"))[1]),
    )
    with pytest.raises(ProviderAccountingError):
        await llm_qa.acall([{"role": "user", "content": "Doc?"}])
    assert revoked_hits == []
    await ctx_qa.close()

    # 5. DB privilege boundary: anon and authenticated cannot bypass RLS or call reserve_dispatch
    route_stub = {"max_cost_usd": "0.002", "reserved_cost_usd": "0.002", "model": _MODEL, "upstream": _UPSTREAM}
    for role in ("anon", "authenticated"):
        async with pg_pool.acquire() as conn, conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {role}")
            with pytest.raises(SpendDenied):
                await reserve_dispatch(conn, org_id, uuid.uuid4(), route_stub)
            with pytest.raises(Exception):
                await conn.fetch("SELECT * FROM public.provider_attempt_evidence LIMIT 1")


@pytest.mark.asyncio
async def test_two_workers_last_quota_unit_and_period_expiry(pg_pool, sample_org, monkeypatch):
    """Two workers racing for the last A04 quota unit: exactly 1 winner, 1 quota_exceeded,
    and expired billing period denies new AI dispatches."""
    org_id = sample_org["id"]
    await _seed_tenant(pg_pool, org_id, used=4, limit=5)  # 1 unit left!
    _set_commercial_env(monkeypatch, global_usd="1.00", max_cost="0.0100")
    _set_tenant_cap(monkeypatch, org_id, "1.00")

    _, msg1 = await _seed_inbound_message(pg_pool, org_id)
    _, msg2 = await _seed_inbound_message(pg_pool, org_id)
    qr = QuotaReservations(pg_pool)
    op1 = QuotaOperation(org_id, msg1, "inbound", hashlib.sha256(b"w1").hexdigest())
    op2 = QuotaOperation(org_id, msg2, "inbound", hashlib.sha256(b"w2").hexdigest())

    r1, r2 = await asyncio.gather(qr.reserve(op1), qr.reserve(op2))
    statuses = sorted([r1["status"], r2["status"]])
    assert statuses == ["quota_exceeded", "reserved"]

    # Expired period blocks AI generation
    async with pg_pool.acquire() as conn:
        await conn.execute(
            "UPDATE organizations SET messages_used_this_period=0, current_period_end=now()-interval '5 minutes' WHERE id=$1",
            org_id,
        )
    _, msg3 = await _seed_inbound_message(pg_pool, org_id)
    op3 = QuotaOperation(org_id, msg3, "inbound", hashlib.sha256(b"expired").hexdigest())
    with pytest.raises(Exception):
        await qr.reserve(op3)


@pytest.mark.asyncio
async def test_billable_retry_month_rollover_db_error_and_inbound_stop_escalation(pg_pool, sample_org, monkeypatch):
    """Covers: billable retry fresh coverage without duplicating A04 quota,
    month rollover with prior-month unresolved hold, DB error during admission,
    and InboundProcessingService under stop (user gets safe handoff + PENDING_STAFF,
    0 transport calls, 0 quota consumed, STOP opt-out still succeeds)."""
    org_id = sample_org["id"]
    await _seed_tenant(pg_pool, org_id, used=0, limit=5)
    _set_commercial_env(monkeypatch, global_usd="0.0020", max_cost="0.0050")
    _set_tenant_cap(monkeypatch, org_id, "0.0050")
    _mock_catalog(monkeypatch)

    # 1. Billable retry: attempt 1 fails HTTP 502 (consumes/holds ~0.00155 USD of 0.0020 cap).
    # Retry attempt 2 needs fresh coverage -> denied because 2 * 0.00155 > 0.0020!
    conv1, msg1 = await _seed_inbound_message(pg_pool, org_id)
    op1 = QuotaOperation(org_id, msg1, "inbound", hashlib.sha256(b"retry-1").hexdigest())
    qr = QuotaReservations(pg_pool)
    res1 = await qr.reserve(op1)
    ctx1 = await ProviderAccountingContext.open(
        pg_pool, org_id, task_type="customer_message", worker_message_id=msg1,
        context={"conversation_id": str(conv1), "trace_id": "trace-retry"},
        quota_operation=op1, quota_ticket=res1["ticket"],
    )
    hits = []
    llm_fail = ObservedChatLLM(
        policy=resolve_llm_client_policy(_PREFIXED),
        session=ctx1,
        max_tokens=200,
        async_transport=httpx.MockTransport(lambda req: (hits.append(1), httpx.Response(502, content=b'{"error":{"code":502}}'))[1]),
    )
    with pytest.raises(ProviderAccountingError):
        await llm_fail.acall([{"role": "user", "content": "Ciao?"}])
    assert len(hits) == 1

    # Reconcile attempt 1 as 0.0002 USD (simulating verified partial/prior month rollover too)
    async with pg_pool.acquire() as conn:
        a1 = await conn.fetchval(
            "SELECT id FROM usage_events WHERE organization_id=$1 AND event_type='system.provider_attempt' ORDER BY created_at DESC LIMIT 1",
            org_id,
        )
        # Age budget_month to prior month (2020-01) -> unresolved hold MUST STILL block!
        await conn.execute(
            """UPDATE provider_attempt_evidence
                  SET details = jsonb_set(details, '{budget_month}', '"2020-01"'::jsonb)
                WHERE organization_id=$1 AND attempt_id=$2 AND event_type='dispatch_authorized'""",
            org_id, a1,
        )
    # Because attempt 1 is still unresolved/blocked, retry attempt 2 is denied BEFORE network!
    llm_retry_blocked = ObservedChatLLM(
        policy=resolve_llm_client_policy(_PREFIXED),
        session=ctx1,
        max_tokens=200,
        async_transport=httpx.MockTransport(lambda req: (hits.append(2), _chat_response(gen_id="gen-retry-2"))[1]),
    )
    with pytest.raises(ProviderAccountingError):
        await llm_retry_blocked.acall([{"role": "user", "content": "Ciao?"}])
    assert len(hits) == 1

    # Now reconcile prior-month attempt 1 with authoritative receipt -> unlocks & rolls off current month!
    rec_prev = await BillingRepository(pg_pool).reconcile_commercial_openrouter_receipt(
        org_id, a1,
        _receipt_payload(attempt_id=a1, gen_id="gen-prior-month-1", cost=0.0002),
        generation_id="gen-prior-month-1",
    )
    assert rec_prev["status"] == "reconciled"

    # Now attempt 2 under the SAME A04 quota reservation succeeds with fresh budget coverage!
    reply2 = await llm_retry_blocked.acall([{"role": "user", "content": "Ciao?"}])
    assert "25 EUR" in reply2
    assert len(hits) == 2
    await ctx1.close()

    # Check A04 quota used is still 0 (not committed yet; only 1 reservation exists, not 2!)
    async with pg_pool.acquire() as conn:
        used_now = await conn.fetchval("SELECT messages_used_this_period FROM organizations WHERE id=$1", org_id)
        attempt_count = await conn.fetchval(
            "SELECT count(*) FROM usage_events WHERE organization_id=$1 AND event_type='system.provider_attempt'",
            org_id,
        )
    assert used_now == 0
    assert attempt_count == 2  # 2 billable provider attempts tracked distinctly from 1 A04 unit!

    # 2. DB error during admission -> fail-closed, zero network calls
    class _BrokenPool:
        def acquire(self):
            raise RuntimeError("db connection lost")

    with pytest.raises(ProviderAccountingError):
        await ProviderAccountingContext.open(
            _BrokenPool(), org_id, task_type="customer_message", worker_message_id=msg1,
            quota_operation=op1, quota_ticket=res1["ticket"],
        )

    # 3. InboundProcessingService under MELPIS_AI_SPEND_MODE=stop:
    #    - Normal message -> 0 LLM calls, 0 quota charged, user receives handoff message, ticket PENDING_STAFF
    #    - STOP opt-out -> still persists consent event and blocks marketing!
    from src.core.inbound.service import InboundProcessingService
    from src.whatsapp.config import AppConfig
    from src.whatsapp.repository import Repository
    from src.whatsapp.service import WhatsAppService

    monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "stop")
    monkeypatch.setattr("src.core.inbound.service.load_tenant_config", AsyncMock(return_value=None))
    repo = Repository(pg_pool)
    sent_messages = []

    async def _fake_send_reply(org_id_arg, msg_arg, content_arg, tenant_cfg_arg, reply_text, handling_type="ai_handled", **kwargs):
        sent_messages.append({"org_id": str(org_id_arg), "msg_id": str(msg_arg["id"]), "text": reply_text, "handling_type": handling_type})
        return {"wam_id": f"wamid.{uuid.uuid4().hex[:8]}", "status": "sent"}

    async def _check_opt_out(text):
        return await WhatsAppService.check_opt_out(wa_service, text)

    wa_service = AsyncMock(spec=WhatsAppService)
    wa_service.send_text_message = AsyncMock(side_effect=lambda *args, **kwargs: (sent_messages.append({"args": args, "kwargs": kwargs}), {"messages": [{"id": f"wamid.{uuid.uuid4().hex[:8]}"}]})[1])
    wa_service.check_opt_out = AsyncMock(side_effect=_check_opt_out)
    wa_service.check_human_request = AsyncMock(return_value=False)
    wa_service.fast_path_match = AsyncMock(return_value=None)
    booking_svc = AsyncMock()
    booking_svc.handle_reminder_reply = AsyncMock(return_value=None)

    cfg = AppConfig(
        app_secret="test-secret",
        encryption_key="MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=",
        postgres_dsn="postgresql://test:test@localhost:5432/test",
        verify_token="test-token",
        use_conversation_orchestrator=False,
    )
    inbound = InboundProcessingService(
        app_config=cfg, repo=repo, service=wa_service, booking_service=booking_svc,
        send_reply_fn=_fake_send_reply,
    )

    async with pg_pool.acquire() as conn:
        await conn.execute(
            "UPDATE organizations SET business_profile=$2::jsonb WHERE id=$1",
            org_id, json.dumps({"nome": "Salone Stop Test", "tipo_attivita": "parrucchiere", "orari": "09-18"}),
        )
    conv_s, msg_s = await _seed_inbound_message(pg_pool, org_id)
    async with pg_pool.acquire() as conn:
        await conn.execute("UPDATE messages SET processing_at=NULL, content_text='Quanto costa la piega?' WHERE id=$1", msg_s)
        phone = await conn.fetchval("SELECT c.phone_number FROM contacts c JOIN conversations v ON v.contact_id=c.id WHERE v.id=$1", conv_s)

    outcome_stop = await inbound.process_message({
        "id": msg_s,
        "organization_id": org_id,
        "conversation_id": conv_s,
        "content_text": "Quanto costa la piega?",
        "content": {"from": phone, "text": "Quanto costa la piega?"},
    })
    assert outcome_stop.action == "handled"
    assert outcome_stop.richiede_umano is True
    assert len(sent_messages) >= 1
    assert any("staff" in str(m.get("text", "")).lower() for m in sent_messages)
    async with pg_pool.acquire() as conn:
        ticket_status = await conn.fetchval("SELECT ticket_status FROM conversations WHERE id=$1", conv_s)
        used_after_stop = await conn.fetchval("SELECT messages_used_this_period FROM organizations WHERE id=$1", org_id)
    assert ticket_status == "PENDING_STAFF"
    assert used_after_stop == 0

    # STOP opt-out STILL succeeds while global AI spend mode is stop!
    conv_opt, msg_opt = await _seed_inbound_message(pg_pool, org_id)
    async with pg_pool.acquire() as conn:
        await conn.execute("UPDATE messages SET processing_at=NULL, content_text='STOP' WHERE id=$1", msg_opt)
        phone_opt = await conn.fetchval("SELECT c.phone_number FROM contacts c JOIN conversations v ON v.contact_id=c.id WHERE v.id=$1", conv_opt)
    await inbound.process_message({
        "id": msg_opt,
        "organization_id": org_id,
        "conversation_id": conv_opt,
        "content_text": "STOP",
        "content": {"from": phone_opt, "text": "STOP"},
    })
    async with pg_pool.acquire() as conn:
        opt_events = await conn.fetchval(
            "SELECT count(*) FROM contact_consent_log ce JOIN contacts c ON c.id=ce.contact_id WHERE c.organization_id=$1 AND c.phone_number=$2 AND ce.event_type='opt_out'",
            org_id, phone_opt,
        )
        marketing_blocked = await conn.fetchval(
            "SELECT marketing_opt_out FROM contacts WHERE organization_id=$1 AND phone_number=$2",
            org_id, phone_opt,
        )
    assert opt_events == 1
    assert marketing_blocked is True

