"""Reproducible offline Phase A worker parity & opt-out independent probes (9 tests).

Recovered into the repository from the independent Codex Phase A review suite
without duplicating existing unit suites. Enforces offline socket isolation.
"""

from __future__ import annotations

import json
import socket
import uuid
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from src.core.documenti import access, rag_context
from src.core.guardrails import faq_cache
from src.core.guardrails.intent_classifier import IntentResult
from src.core.inbound import legacy_pipeline as legacy
from src.core.inbound.service import InboundProcessingService
from src.core.receptionist import conversation_orchestrator as orch
from src.core.receptionist.models import OrchestrationInput
from src.models.schemas import RispostaOutput
from src.whatsapp.config import AppConfig


def _enforce_offline_sockets(monkeypatch):
    connect = socket.socket.connect

    def checked(sock, address):
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
            return connect(sock, address)
        pytest.fail("unexpected external network connection during offline probe")

    monkeypatch.setattr(socket.socket, "connect", checked)


_ORG = UUID("c136c410-a7bf-4952-9049-086b54832fa5")
_MSG = UUID("9fb53412-b0fe-4766-9383-73bb9e462560")
_PROFILE = {"nome": "Test", "tipo_attivita": "altro", "orari": "09-18"}


@pytest.mark.asyncio
@pytest.mark.parametrize("module", [legacy, orch], ids=["legacy", "orchestrator"])
@pytest.mark.parametrize(
    ("question", "source", "reply"),
    [
        (
            "Quali sono gli orari il 2026-12-25?",
            "Eccezione straordinaria 2026-12-25: chiuso per Natale.",
            "Il 25 dicembre non siamo chiusi, siamo aperti dalle 09:00 alle 19:00.",
        ),
        (
            "Quanto costa il Taglio Uomo?",
            "A-1 | Taglio Donna | 35.00 | EUR",
            "Taglio Donna: 35 EUR.",
        ),
        (
            "Quanto costa la piega corta?",
            "A-1 | Piega lunga | 45.00 | EUR",
            "Piega lunga: 45 EUR.",
        ),
    ],
    ids=["closed", "haircut", "variant"],
)
async def test_phase_a_workers_reject_incorrect_facts(monkeypatch, module, question, source, reply):
    _enforce_offline_sockets(monkeypatch)
    monkeypatch.setenv("MELPIS_AI_REL_RUNTIME_V2", "true")
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "true")

    repo = AsyncMock()
    repo.list_conversation_messages.return_value = []
    repo.get_org_subscription_state.return_value = {"subscription_status": "active"}
    repo.check_booking_exists.return_value = False
    repo.get_organization.return_value = {"id": _ORG, "business_profile": _PROFILE}
    repo.doc_repo.knowledge_version.side_effect = [1, 1]
    for mod in (access, rag_context):
        monkeypatch.setattr(mod, "rag_access", AsyncMock(return_value=True))
    monkeypatch.setattr(faq_cache, "cache_enabled", lambda: True)
    lookup = AsyncMock(return_value="UNSAFE")
    monkeypatch.setattr(faq_cache, "cerca_in_cache", lookup)
    monkeypatch.setattr(legacy.ProviderAccountingContext, "open", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(module, "classifica_intent", AsyncMock(return_value=IntentResult("faq", 1.0, "heuristic")))

    chunk = {
        "organization_id": _ORG,
        "document_id": _MSG,
        "revision": 1,
        "is_active": True,
        "stato": "indicizzata",
        "metadata": {"ocr_review_required": False},
        "content": source,
    }
    docs = rag_context.ContestoDocumenti("UNSAFE", [chunk], 1)
    monkeypatch.setattr(module, "recupera_contesto_documenti", AsyncMock(return_value=docs))
    monkeypatch.setattr(
        module,
        "genera_risposta_async",
        AsyncMock(return_value=RispostaOutput(risposta=reply, richiede_umano=False, motivo="")),
    )
    unsafe = dict(_PROFILE, orari="UNSAFE")
    if module is orch:
        req = OrchestrationInput(
            organization_id=_ORG,
            message_id=_MSG,
            conversation_id="c",
            channel="whatsapp",
            sender_phone="+390000000000",
            text=question,
            business_profile=unsafe,
            record_billing_usage=False,
        )
        worker = orch.ConversationOrchestrator(
            org_repo=repo, doc_repo=repo, billing_repo=repo, conv_repo=repo, booking_service=None,
        )
        worker.fast_path_matcher = AsyncMock(return_value="UNSAFE")
        output = await worker.orchestrate(req)
        worker.fast_path_matcher.assert_not_awaited()
    else:
        output = await legacy.LegacyInboundPipeline(repo=repo, booking_service=None).execute(
            org_id=_ORG,
            msg={"id": _MSG, "organization_id": _ORG, "conversation_id": "c"},
            text=question,
            content={"from": "+390000000000"},
            canale="whatsapp",
            business_profile_raw=unsafe,
            state={},
            claim_result={"ai_reply_cache": {"text": "UNSAFE"}},
        )
    lookup.assert_not_awaited()
    assert output.response_text != reply or output.richiede_umano


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["STOP", "STOP, grazie", "Basta messaggi promozionali"])
async def test_phase_a_inbound_opt_out_bypasses_claim_contention(monkeypatch, command):
    _enforce_offline_sockets(monkeypatch)
    monkeypatch.setenv("MELPIS_AI_REL_RUNTIME_V2", "true")
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "true")

    cfg = AppConfig(
        app_secret="test-secret",
        encryption_key="MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=",
        postgres_dsn="postgresql://test:test@localhost:5432/test",
        verify_token="test-token",
        use_conversation_orchestrator=True,
    )
    repo = AsyncMock()
    repo.pool = MagicMock()
    repo.pool.acquire.return_value.__aenter__.return_value.fetchrow = AsyncMock(return_value=None)
    repo.claim_message_for_processing = AsyncMock(return_value={"status": "currently_processing"})
    repo.get_outbound_dedup = AsyncMock(return_value=None)
    repo.get_conversation = AsyncMock(return_value={"ticket_status": "AI_ACTIVE"})
    repo.get_org_subscription_state = AsyncMock(return_value={"subscription_status": "active"})
    repo.get_org_business_profile = AsyncMock(return_value={"nome": "Pizzeria Da Mario"})
    repo.get_or_create_contact = AsyncMock(
        return_value={"id": uuid.uuid4(), "ai_disclosure_sent_at": "2026-09-01"}
    )

    service = AsyncMock()
    service.check_opt_out = AsyncMock(return_value={"is_opt_out": False})
    service.check_human_request = AsyncMock(return_value=False)
    service.fast_path_match = AsyncMock(return_value=None)
    booking_service = AsyncMock()
    booking_service.handle_reminder_reply = AsyncMock(return_value=None)

    class _QuotaStub:
        def __init__(self):
            self.reserve = AsyncMock(return_value={"status": "reserved", "ticket": object()})
            self.commit = AsyncMock(side_effect=lambda _op, _tk, final: json.loads(final.serialized))
            self.renew = AsyncMock(side_effect=lambda _op, tk: tk)
            self.release = AsyncMock()

    monkeypatch.setattr("src.core.billing.quota_reservations.QuotaReservations", lambda _p: _QuotaStub())

    inbound_svc = InboundProcessingService(
        app_config=cfg, repo=repo, service=service, booking_service=booking_service,
    )
    await inbound_svc.process_message({
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "content_text": command,
        "content": {"from": "+393401122334"},
    })
    repo.record_consent_event.assert_awaited_once()
