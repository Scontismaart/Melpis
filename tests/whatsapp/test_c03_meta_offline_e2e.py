"""Chained offline PostgreSQL E2E verification for #98 (C03 Meta WhatsApp).

Exercises the real FastAPI webhook ingress (HMAC verification + fast ACK),
durable meta_webhook_inbox persistence, WebhookInboxWorker ingestion,
duplicate wam_id replay protection, fail-closed STOP opt-out + audit, and
OPERATORE human escalation without contacting external Meta APIs.
"""

import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.core.workers.webhook_inbox_worker import WebhookInboxWorker
from src.whatsapp.inbound_processor import InboundProcessor
from src.whatsapp.router import create_router
from src.whatsapp.service import WhatsAppService

pytestmark = pytest.mark.asyncio


def _make_webhook_body(phone_number_id: str, sender: str, wam_id: str, text: str) -> bytes:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "waba-c03-offline",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {
                        "display_phone_number": "39000000000",
                        "phone_number_id": phone_number_id,
                    },
                    "contacts": [{
                        "profile": {"name": "Cliente C03"},
                        "wa_id": sender,
                    }],
                    "messages": [{
                        "from": sender,
                        "id": wam_id,
                        "timestamp": str(int(time.time())),
                        "type": "text",
                        "text": {"body": text},
                    }],
                },
            }],
        }],
    }
    return json.dumps(payload).encode("utf-8")


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


async def test_c03_meta_webhook_replay_stop_and_operator_handoff_e2e(pg_pool, repo, app_config):
    org_id = uuid.uuid4()
    phone_number_id = "987654321098"
    sender_phone = "393331112233"
    now = datetime.now(timezone.utc)

    async with pg_pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO organizations (
                   id, name, subscription_status, plan, messages_limit,
                   messages_used_this_period, current_period_start, current_period_end,
                   business_profile
               ) VALUES ($1, 'Ristorante C03 Test', 'active', 'pro', 500, 0, $2, $3, $4::jsonb)""",
            org_id,
            now - timedelta(days=1),
            now + timedelta(days=29),
            json.dumps({
                "nome": "Ristorante C03 Test",
                "verticale": "ristorante",
                "orari": "12:00-23:00",
                "indirizzo": "Via Prova 1",
            }),
        )
        await conn.execute(
            """INSERT INTO whatsapp_accounts
               (id, organization_id, phone_number_id, waba_id, access_token)
               VALUES ($1, $2, $3, 'waba-c03-offline', 'encrypted-test-token')""",
            uuid.uuid4(), org_id, phone_number_id,
        )

    app = FastAPI()
    app.include_router(create_router(app_config, repo))
    inbox_worker = WebhookInboxWorker(repo)

    sent_payloads: list[tuple[str, dict]] = []
    wa_service = WhatsAppService(app_config=app_config, repo=repo)
    real_send = wa_service.send_whatsapp_message

    async def _fake_send(*args, **kwargs):
        to_number = kwargs.get("to_number", args[1] if len(args) > 1 else "")
        payload = kwargs.get("payload", args[2] if len(args) > 2 else {})
        sent_payloads.append((to_number, payload))
        return {"wam_id": f"wamid.out.{len(sent_payloads)}", "status": "sent"}

    wa_service.send_whatsapp_message = AsyncMock(side_effect=_fake_send)
    wa_service.fast_path_match = AsyncMock(return_value=None)

    fake_tenant_cfg = MagicMock()
    fake_tenant_cfg.phone_number_id = phone_number_id
    fake_tenant_cfg.access_token = "test-access-token"
    fake_tenant_cfg.business_profile = {"nome": "Ristorante C03 Test", "verticale": "ristorante"}

    processor = InboundProcessor(app_config, repo, wa_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1) Invalid signature fails closed before touching durable inbox
        bad_body = _make_webhook_body(phone_number_id, sender_phone, "wamid.c03.bad", "Ciao")
        bad_resp = await client.post(
            "/webhooks/whatsapp",
            content=bad_body,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=deadbeef"},
        )
        assert bad_resp.status_code in (401, 403)

        # 2) Valid OPERATORE escalation + duplicate replay with identical wam_id
        op_body = _make_webhook_body(phone_number_id, sender_phone, "wamid.c03.op.1", "OPERATORE")
        headers = {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign(app_config.app_secret, op_body),
        }
        r1 = await client.post("/webhooks/whatsapp", content=op_body, headers=headers)
        r2 = await client.post("/webhooks/whatsapp", content=op_body, headers=headers)
        assert r1.status_code == 200
        assert r2.status_code == 200

        # Drain inbox worker: duplicate event_key/wam_id produces exactly 1 inbound message
        while await inbox_worker.process_next_batch() > 0:
            pass

        with patch("src.whatsapp.inbound_processor.load_tenant_config", AsyncMock(return_value=fake_tenant_cfg)):
            await processor.process_next_batch()
            # Re-running processor must NOT send a duplicate handoff reply
            await processor.process_next_batch()

        assert len(sent_payloads) == 1
        assert sent_payloads[0][0] == sender_phone

        async with pg_pool.acquire() as conn:
            msg_count = await conn.fetchval(
                "SELECT count(*) FROM messages WHERE organization_id = $1 AND wam_id = 'wamid.c03.op.1'",
                org_id,
            )
            ticket_status = await conn.fetchval(
                "SELECT ticket_status FROM conversations WHERE organization_id = $1 LIMIT 1",
                org_id,
            )
        assert msg_count == 1
        assert ticket_status == "PENDING_STAFF"

        # 3) STOP opt-out + duplicate replay: persisted, audited, zero extra outbound
        stop_body = _make_webhook_body(phone_number_id, sender_phone, "wamid.c03.stop.1", "STOP")
        stop_headers = {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign(app_config.app_secret, stop_body),
        }
        s1 = await client.post("/webhooks/whatsapp", content=stop_body, headers=stop_headers)
        s2 = await client.post("/webhooks/whatsapp", content=stop_body, headers=stop_headers)
        assert s1.status_code == 200
        assert s2.status_code == 200

        while await inbox_worker.process_next_batch() > 0:
            pass

        with patch("src.whatsapp.inbound_processor.load_tenant_config", AsyncMock(return_value=fake_tenant_cfg)):
            await processor.process_next_batch()
            await processor.process_next_batch()

        # STOP sends no extra AI reply, persists 1 consent event + audit, and blocks subsequent marketing sends
        assert len(sent_payloads) == 1
        prefs = await repo.get_contact_prefs(org_id, sender_phone)
        assert prefs["marketing_opt_out"] is True
        with pytest.raises(WhatsAppService.MessageBlockedByOptOut):
            await real_send(
                org_id,
                sender_phone,
                {"type": "text", "text": {"body": "Promo"}},
                "marketing",
                MagicMock(),
                fake_tenant_cfg,
            )
        async with pg_pool.acquire() as conn:
            opt_out_events = await conn.fetchval(
                """SELECT count(*) FROM contact_consent_log l
                   JOIN contacts c ON c.id = l.contact_id
                   WHERE c.organization_id = $1 AND l.event_type = 'opt_out'""",
                org_id,
            )
            audit_rows = await conn.fetchval(
                "SELECT count(*) FROM audit_log WHERE organization_id = $1",
                org_id,
            )
        assert opt_out_events == 1
        assert audit_rows >= 1
