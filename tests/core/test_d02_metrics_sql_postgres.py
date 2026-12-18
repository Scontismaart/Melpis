"""Activity 4 — PostgreSQL verification of the D02 Beta Onboarding Kit read-only SQL metrics pack.

Extracts and runs the exact SQL queries from Section 4 (4.1–4.5) of
`docs/operations/d02-beta-onboarding-kit.md` against real PG17 with synthetic
multi-tenant data, asserting zero schema drift, read-only safety, and accurate metrics.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest


pytestmark = pytest.mark.asyncio


def _extract_d02_sql_statements() -> list[str]:
    md = Path("docs/operations/d02-beta-onboarding-kit.md").read_text(encoding="utf-8")
    sec4 = md.split("## 4. Pack SQL Operativo", 1)[1].split("## 5. Checklist", 1)[0]
    blocks = re.findall(r"```sql\s*(.*?)```", sec4, flags=re.S)
    stmts: list[str] = []
    for blk in blocks:
        for raw in blk.split(";"):
            cleaned = "\n".join(
                ln for ln in raw.splitlines() if not ln.strip().startswith("--")
            ).strip()
            if cleaned:
                stmts.append(cleaned)
    return stmts


async def test_d02_kit_readonly_sql_pack_executes_cleanly_on_postgres(pg_pool, sample_org):
    stmts = _extract_d02_sql_statements()
    assert len(stmts) == 7, f"Expected 7 read-only statements in D02 sections 4.1-4.5, got {len(stmts)}"

    # Every statement in the operator pack MUST be strictly read-only (SELECT or WITH)
    for idx, sql in enumerate(stmts, 1):
        head = sql.lstrip().split(None, 1)[0].upper()
        assert head in {"SELECT", "WITH"}, f"D02 query #{idx} is not read-only: {head}"
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|GRANT)\b", sql, re.I)

    org_id = sample_org["id"]
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    att_verified = uuid.uuid4()
    att_open = uuid.uuid4()
    conv_id = uuid.uuid4()
    contact_id = uuid.uuid4()
    msg_id = uuid.uuid4()

    # Seed realistic synthetic multi-table rows for D02 metrics
    async with pg_pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO contacts (id, organization_id, phone_number)
               VALUES ($1, $2, '+393409990001')""",
            contact_id, org_id,
        )
        await conn.execute(
            """INSERT INTO conversations (id, organization_id, contact_id, ticket_status, pending_staff_at)
               VALUES ($1, $2, $3, 'PENDING_STAFF', now())""",
            conv_id, org_id, contact_id,
        )
        await conn.execute(
            """INSERT INTO messages (id, organization_id, conversation_id, direction, message_type,
                                     content, content_text, status, processing_at, dead_letter_count, handling_type)
               VALUES ($1, $2, $3, 'inbound', 'text', '{"text":"ciao"}'::jsonb, 'ciao', 'processing', now(), 1, 'ai_generation_failed')""",
            msg_id, org_id, conv_id,
        )
        worker_id = uuid.uuid4()
        await conn.execute(
            """INSERT INTO usage_events (id, organization_id, event_type, quantity, metadata)
               VALUES ($1, $3, 'llm_call', 1, '{}'::jsonb),
                      ($2, $3, 'llm_call', 1, '{}'::jsonb)""",
            att_verified, att_open, org_id,
        )
        await conn.execute(
            """INSERT INTO provider_attempt_runtime
                   (attempt_id, organization_id, worker_id, lease_epoch, dispatch_state, generation_id, updated_at)
               VALUES ($1, $3, $4, 1, 'verified', 'gen-d02-1', now()),
                      ($2, $3, $4, 1, 'uncertain', NULL, now())""",
            att_verified, att_open, org_id, worker_id,
        )
        await conn.execute(
            """INSERT INTO provider_attempt_evidence
                   (id, organization_id, attempt_id, worker_id, lease_epoch, event_type, details)
               VALUES
                   (gen_random_uuid(), $1, $2, $7, 1, 'dispatch_authorized', $4::jsonb),
                   (gen_random_uuid(), $1, $2, $7, 1, 'openrouter_generation_verified', $5::jsonb),
                   (gen_random_uuid(), $1, $2, $7, 1, 'attempt_reconciled', '{"source":"openrouter_generation_api"}'::jsonb),
                   (gen_random_uuid(), $1, $3, $7, 1, 'dispatch_authorized', $6::jsonb)""",
            org_id,
            att_verified,
            att_open,
            json.dumps({"budget_month": month, "budget_hold_usd": "0.020000"}),
            json.dumps({"generation_id": "gen-d02-1", "provider_cost_usd": "0.005000", "cost_currency": "USD"}),
            json.dumps({"budget_month": month, "budget_hold_usd": "0.015000"}),
            worker_id,
        )

    # Execute all 7 D02 statements inside a READ ONLY transaction
    results = []
    async with pg_pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            for sql in stmts:
                rows = await conn.fetch(sql)
                results.append([dict(r) for r in rows])

    # 4.1 Organizations overview includes synthetic tenant
    assert any(r["organization_id"] == org_id for r in results[0])
    # 4.2 Verified vs open hold USD matches seeded values (0.005000 verified, 0.015000 open hold)
    spend_rows = [r for r in results[1] if r["organization_id"] == org_id]
    assert len(spend_rows) == 1
    assert spend_rows[0]["total_dispatches"] == 2
    assert spend_rows[0]["verified_dispatches"] == 1
    assert str(spend_rows[0]["verified_usd"]) == "0.005000"
    assert str(spend_rows[0]["open_hold_usd"]) == "0.015000"
    # 4.3 Unresolved provider attempts reports the 1 uncertain attempt
    uncertain_rows = [r for r in results[2] if r["organization_id"] == org_id]
    assert len(uncertain_rows) == 1 and uncertain_rows[0]["dispatch_state"] == "uncertain"
    # 4.4b Dead-letter / error messages reports 1
    assert any(r["organization_id"] == org_id and r["total"] >= 1 for r in results[4])
    # 4.4c Pending staff conversations reports 1
    assert any(r["organization_id"] == org_id and r["pending_staff_conversations"] >= 1 for r in results[5])
