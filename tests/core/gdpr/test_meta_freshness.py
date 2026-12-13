"""Regression coverage for the signed event and restore boundaries."""
from time import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

from src.core.channels.inbound import meta_freshness as gate
from src.core.db.repositories.message_repo import MessageRepository
from src.core.db.repositories.webhook_inbox_repo import WebhookInboxRepository
from src.whatsapp.models import ChangeValue
from src.whatsapp.repository import Repository
from tests.core.gdpr.test_ingress_a06 import _erase_contact
from tests.core.test_quota_reservation_lifecycle import _inbound_message


def test_fragment_clock_and_restore_skew(monkeypatch):
    now = 1800000000
    monkeypatch.delenv("MELPIS_META_RESUME_AFTER", raising=False)
    with patch.object(gate, "time", SimpleNamespace(time=lambda: now)):
        for stamp in (None, "invalid", "0", str(now-86400), str(now+301)):
            assert not gate.eligible(stamp)
        assert gate.eligible(str(now-86399))
        assert not gate.eligible(now, instagram=True)
        assert gate.eligible(now*1000, instagram=True)
        monkeypatch.setenv("MELPIS_META_RESUME_AFTER", str(now-60))
        assert not gate.eligible(str(now+240))
        assert not gate.eligible((now+240)*1000+999, instagram=True)
        monkeypatch.setenv("MELPIS_META_RESUME_AFTER", "invalid")
        with pytest.raises(RuntimeError):
            gate.eligible(str(now))
    assert not gate.restrictive_template(SimpleNamespace(message_template_status="APPROVED"), "org", "trace")
    assert gate.restrictive_template(SimpleNamespace(message_template_status="PAUSED"), "org", "trace")


@pytest.mark.asyncio
async def test_stale_opt_out_mixed_batch_and_erased_subject(pg_pool, sample_org, other_org, monkeypatch, caplog):
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("GDPR_ERASURE_EXECUTION_ENABLED", "true")
    org = sample_org["id"]
    await _erase_contact(pg_pool, org, "15550001111")
    repo = Repository(pg_pool)
    raw = {"messages": [
        {"id":"old", "from":"15550001111", "type":"text", "text":{"body":"STOP"}},
        {"id":"click", "from":"15550002222", "type":"interactive",
         "interactive":{"button_reply":{"id":"opt_out"}}},
        {"id":"click2", "from":"15550005555", "type":"interactive", "timestamp":str(int(time())),
         "interactive":{"button_reply":{"id":"other", "title":"STOP"}}},
        {"id":"ambiguous", "from":"15550003333", "type":"text", "text":{"body":"cancellazione dati"}},
        {"id":"fresh", "from":"15550004444", "type":"text", "timestamp":str(int(time()))},
    ], "contacts":[{"wa_id":"15550002222"}, {"wa_id":"15550004444"}]}
    for _ in range(2):
        value = ChangeValue.model_validate(raw)
        assert await gate.whatsapp_fragments(repo, org, value, "review")
        assert [msg.id for msg in value.messages] == ["fresh"]
        assert [c.wa_id for c in value.contacts] == ["15550004444"]
    row = await pg_pool.fetchrow("""
        SELECT COUNT(*) AS n, bool_and(marketing_opt_out AND consent_status='withdrawn') AS blocked
        FROM contacts WHERE organization_id=$1 AND deleted_at IS NULL AND phone_number IN ('15550002222','15550005555')""", org)
    assert row["n"] == 2 and row["blocked"]
    assert await pg_pool.fetchval("""SELECT count(*) FROM audit_log
        WHERE organization_id=$1 AND action='consent.opt_out'""", org) == 2
    assert not await pg_pool.fetchval("""SELECT EXISTS(SELECT FROM contacts
        WHERE phone_number IN ('15550001111','15550003333') AND deleted_at IS NULL)""")
    assert not await pg_pool.fetchval("SELECT EXISTS(SELECT FROM contacts WHERE organization_id=$1)", other_org["id"])
    assert "meta_manual_review_required" in caplog.text
    assert "15550002222" not in caplog.text and "cancellazione dati" not in caplog.text


@pytest.mark.asyncio
async def test_pre_restore_queue_never_reclaimed_even_after_lease_expiry(pg_pool, sample_org, monkeypatch):
    org = sample_org["id"]
    old = await _inbound_message(pg_pool, org, status="received_pending_ai")
    outbound = await _inbound_message(pg_pool, org, direction="outbound", status="queued")
    repo = MessageRepository(pg_pool)
    inbox = WebhookInboxRepository(pg_pool)
    await inbox.enqueue(org, "whatsapp", {"synthetic": True}, "old")
    boundary = int(time())-600
    for table in ("messages", "meta_webhook_inbox"):
        await pg_pool.execute(f"UPDATE {table} SET created_at=to_timestamp($1::bigint)+interval '999 milliseconds' WHERE organization_id=$2", boundary, org)
    await pg_pool.execute("""UPDATE meta_webhook_inbox SET status='processing',
        lease_until=now()-interval '1 minute' WHERE organization_id=$1""", org)
    await repo.insert_delivery_attempt(outbound, await pg_pool.fetchval("SELECT now()"))
    monkeypatch.setenv("MELPIS_META_RESUME_AFTER", str(boundary))
    assert not await inbox.claim()
    assert not await repo.claim_inbound_messages()
    assert (await repo.claim_message_for_processing(old, org))["status"] == "not_found"
    assert not await repo.claim_delivery_attempts()
    assert not await repo.claim_outbound_delivery(outbound, organization_id=org)
    fresh = await _inbound_message(pg_pool, org, status="received_pending_ai")
    assert [row["id"] for row in await repo.claim_inbound_messages()] == [fresh]
