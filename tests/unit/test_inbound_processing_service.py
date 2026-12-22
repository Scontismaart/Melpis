import uuid
import json
from types import SimpleNamespace
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.core.inbound.service import InboundProcessingService
from src.core.receptionist.models import OrchestrationOutput
from src.whatsapp.config import AppConfig


@pytest.fixture
def base_config():
    return AppConfig(
        app_secret="test-secret",
        encryption_key="MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=",
        postgres_dsn="postgresql://test:test@localhost:5432/test",
        verify_token="test-token",
        use_conversation_orchestrator=True,
    )


@pytest.fixture
def mock_deps(monkeypatch):
    repo = AsyncMock()
    repo.pool = MagicMock()
    repo.pool.acquire.return_value.__aenter__.return_value.fetchrow = AsyncMock(return_value=None)
    service = AsyncMock()
    booking_service = AsyncMock()

    class QuotaReservationsStub:
        def __init__(self):
            self.reserve = AsyncMock(return_value={"status": "reserved", "ticket": object()})
            self.commit = AsyncMock(side_effect=lambda _operation, _ticket, final: json.loads(final.serialized))
            self.renew = AsyncMock(side_effect=lambda _operation, ticket: ticket)
            self.release = AsyncMock()

    quota = QuotaReservationsStub()
    monkeypatch.setattr(
        "src.core.billing.quota_reservations.QuotaReservations",
        lambda _pool: quota,
    )

    service.check_opt_out = AsyncMock(return_value={"is_opt_out": False})
    service.check_human_request = AsyncMock(return_value=False)
    service.fast_path_match = AsyncMock(return_value=None)
    booking_service.handle_reminder_reply = AsyncMock(return_value=None)

    repo.claim_message_for_processing = AsyncMock(
        return_value={"status": "claimed", "ai_reply_cache": None}
    )
    repo.get_outbound_dedup = AsyncMock(return_value=None)
    repo.check_booking_exists = AsyncMock(return_value=False)
    repo.save_ai_reply = AsyncMock()
    repo.save_outbound_dedup = AsyncMock()
    repo.mark_message_sent = AsyncMock()
    repo.try_mark_replied = AsyncMock(return_value=True)
    repo.get_conversation = AsyncMock(return_value={"ticket_status": "AI_ACTIVE"})
    repo.get_org_subscription_state = AsyncMock(return_value={"subscription_status": "active"})
    repo.get_org_business_profile = AsyncMock(return_value={"nome": "Pizzeria Da Mario"})
    repo.list_conversation_messages = AsyncMock(return_value=[])
    repo.get_or_create_contact = AsyncMock(return_value={"id": uuid.uuid4(), "ai_disclosure_sent_at": "2026-09-01"})

    return {"repo": repo, "service": service, "booking_service": booking_service, "quota": quota}


@pytest.mark.asyncio
async def test_step1_claim_status_yields_or_ignores(base_config, mock_deps):
    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
    )

    msg = {"id": uuid.uuid4(), "organization_id": uuid.uuid4(), "content_text": "Ciao"}

    # Not found
    mock_deps["repo"].claim_message_for_processing.return_value = {"status": "not_found"}
    res = await inbound_svc.process_message(msg)
    assert res.action == "ignored"

    # Currently processing
    mock_deps["repo"].claim_message_for_processing.return_value = {"status": "currently_processing"}
    res = await inbound_svc.process_message(msg)
    assert res.action == "yielded"


@pytest.mark.asyncio
async def test_step2_opt_out_fail_closed(base_config, mock_deps):
    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
    )

    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "content_text": "STOP",
        "content": {"from": "+393401122334"},
    }

    mock_deps["service"].check_opt_out.return_value = {"is_opt_out": True}

    res = await inbound_svc.process_message(msg)
    assert res.action == "handled"
    assert res.handling_type == "opt_out"
    mock_deps["repo"].record_consent_event.assert_awaited_once()
    mock_deps["repo"].try_mark_replied.assert_awaited_once_with(
        msg["id"], handling_type="opt_out", organization_id=msg["organization_id"]
    )
    mock_deps["repo"].claim_message_for_processing.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_is_recorded_when_quota_is_exhausted(base_config, mock_deps):
    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
    )
    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "content_text": "STOP",
        "content": {"from": "+393401122334"},
    }
    mock_deps["service"].check_opt_out.return_value = {"is_opt_out": True}
    mock_deps["quota"].reserve.return_value = {"status": "quota_exceeded"}
    outcome = await inbound_svc.process_message(msg)
    assert outcome.handling_type == "opt_out"
    mock_deps["repo"].record_consent_event.assert_awaited_once()
    mock_deps["repo"].claim_message_for_processing.assert_not_awaited()


@pytest.mark.asyncio
async def test_step3_human_request_escalation(base_config, mock_deps):
    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
    )

    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "content_text": "Voglio parlare con una persona reale",
        "content": {"from": "+393401122334"},
    }

    mock_deps["service"].check_human_request.return_value = True

    with patch("src.core.inbound.service.load_tenant_config") as mock_tc, \
         patch.object(inbound_svc, "_send_reply", new_callable=AsyncMock) as mock_send:
        mock_tc.return_value = MagicMock()
        mock_send.return_value = {"wam_id": "meta-wait-123"}

        res = await inbound_svc.process_message(msg)
        assert res.action == "handled"
        assert res.handling_type == "escalated"
        mock_deps["repo"].escalate_to_human.assert_awaited_once()
        mock_deps["repo"].mark_message_sent.assert_awaited_once_with(
            msg["id"], "meta-wait-123", msg["organization_id"]
        )


@pytest.mark.asyncio
async def test_step7_ticket_claimed_by_operator_skips_ai(base_config, mock_deps):
    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
    )

    mock_deps["repo"].get_conversation.return_value = {"ticket_status": "CLAIMED"}

    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "content_text": "Salve",
    }

    res = await inbound_svc.process_message(msg)
    assert res.action == "handled"
    assert res.handling_type == "claimed_by_operator"
    mock_deps["repo"].try_mark_replied.assert_awaited_once_with(
        msg["id"], handling_type="claimed_by_operator", organization_id=msg["organization_id"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True])
async def test_booking_confirmation_does_not_enter_ai_pipeline(base_config, mock_deps, monkeypatch, verified):
    from src.core.db.repositories.booking_conversation_repo import BookingConversationRepository

    monkeypatch.setenv("C24_PRIVATE_BOOKING_WORKER_ENABLED", "true")
    apply = AsyncMock(return_value={"details_confirmed_current": verified})
    monkeypatch.setattr(BookingConversationRepository, "apply_worker_source", apply)
    orchestrator = AsyncMock()
    service = InboundProcessingService(base_config, mock_deps["repo"], mock_deps["service"],
                                       mock_deps["booking_service"], orchestrator=orchestrator)
    msg = {"id": uuid.uuid4(), "organization_id": uuid.uuid4(), "conversation_id": uuid.uuid4(),
           "content_text": f"CONFIRM {uuid.uuid4()}", "content": {"from": "+390000000000"},
           "canale": "whatsapp"}
    with patch("src.core.inbound.service.load_tenant_config", new=AsyncMock(return_value=None)):
        result = await service.process_message(msg)
    expected = "booking_details_confirmed" if verified else "booking_confirmation_rejected"
    assert result.handling_type == expected
    apply.assert_awaited_once_with(msg["organization_id"], msg["conversation_id"], msg["id"])
    mock_deps["quota"].reserve.assert_not_awaited()
    orchestrator.orchestrate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("canale", ["whatsapp", "instagram"])
async def test_step11_12_orchestration_and_send(base_config, mock_deps, canale):
    mock_orchestrator = AsyncMock()
    mock_orchestrator.orchestrate.return_value = OrchestrationOutput(
        response_text="Siamo aperti tutti i giorni dalle 19:00.",
        richiede_umano=False,
        intent="faq",
        source="llm",
    )
    mock_orchestrator.orchestrate.return_value._quota_final = SimpleNamespace(serialized=json.dumps({
        "risposta": "Siamo aperti tutti i giorni dalle 19:00.", "richiede_umano": False,
        "motivo": "", "categoria": "faq", "prenotazione": None,
    }))

    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
        orchestrator=mock_orchestrator,
    )

    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "content_text": "A che ora aprite?",
        "content": {"from": "+393401122334"},
        "canale": canale,
    }

    with patch("src.core.inbound.service.load_tenant_config") as mock_tc, \
         patch.object(inbound_svc, "_send_reply", new_callable=AsyncMock) as mock_send:
        mock_tc.return_value = MagicMock()
        mock_send.return_value = {"wam_id": "meta-reply-456"}

        res = await inbound_svc.process_message(msg)
        assert res.action == "handled"
        assert res.handling_type == "ai_handled"
        assert res.meta_message_id == "meta-reply-456"

        mock_orchestrator.orchestrate.assert_awaited_once()
        orchestration_input = mock_orchestrator.orchestrate.await_args.args[0]
        assert orchestration_input.channel == canale
        quota_operation = mock_deps["quota"].reserve.await_args.args[0]
        assert quota_operation.channel == "inbound"
        mock_deps["repo"].save_outbound_dedup.assert_awaited_once()
        mock_deps["repo"].mark_message_sent.assert_awaited_once_with(
            msg["id"], "meta-reply-456", msg["organization_id"]
        )
        mock_deps["repo"].try_mark_replied.assert_awaited_once_with(
            msg["id"], handling_type="ai_handled", organization_id=msg["organization_id"]
        )


@pytest.mark.asyncio
async def test_cached_inbound_reply_fails_closed_without_a04_replay(base_config, mock_deps):
    mock_deps["repo"].claim_message_for_processing.return_value = {
        "status": "claimed",
        "ai_reply_cache": {"text": "legacy unverified reply", "richiede_umano": False},
    }
    orchestrator = AsyncMock()
    orchestrator.orchestrate.return_value = OrchestrationOutput(
        response_text="Nuova risposta valida.", richiede_umano=False,
        intent="faq", source="llm",
    )
    orchestrator.orchestrate.return_value._quota_final = SimpleNamespace(serialized=json.dumps({
        "risposta": "Nuova risposta valida.", "richiede_umano": False,
        "motivo": "", "categoria": "faq", "prenotazione": None,
    }))
    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
        orchestrator=orchestrator,
    )
    msg = {
        "id": uuid.uuid4(), "organization_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(), "content_text": "Domanda?",
        "content": {"from": "+393401122334"}, "canale": "whatsapp",
    }
    with patch("src.core.inbound.service.load_tenant_config") as mock_tc, \
         patch.object(inbound_svc, "_send_reply", new_callable=AsyncMock) as mock_send:
        mock_tc.return_value = MagicMock()
        mock_send.return_value = {"wam_id": "meta-retry-verified"}
        result = await inbound_svc.process_message(msg)

    assert result.action == "error"
    assert result.handling_type == "quota_reconciliation_required"
    mock_deps["quota"].reserve.assert_awaited_once()
    orchestrator.orchestrate.assert_not_awaited()
    mock_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_step1_quota_exceeded_hard_cap_bill_001(base_config, mock_deps):
    """Verifica BILL-001 (Invariante 8):
    Se un tenant supera messages_limit, claim_message_and_check_quota restituisce
    status='quota_exceeded'. Il sistema deve bloccare immediatamente ogni chiamata LLM,
    inviare la risposta di cortesia 'troppe richieste', scalare ad operatore umano
    e finalizzare il messaggio come quota_exceeded (hard kill-switch).
    """
    mock_orchestrator = AsyncMock()

    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
        orchestrator=mock_orchestrator,
    )

    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "content_text": "Vorrei informazioni sul servizio",
        "content": {"from": "+393401122334"},
        "canale": "whatsapp",
    }

    mock_deps["quota"].reserve.return_value = {"status": "quota_exceeded"}

    with patch("src.core.inbound.service.load_tenant_config") as mock_tc, \
         patch.object(inbound_svc, "_send_reply", new_callable=AsyncMock) as mock_send:
        mock_tc.return_value = MagicMock()
        mock_send.return_value = {"wam_id": "meta-quota-999"}

        res = await inbound_svc.process_message(msg)

        assert res.action == "handled"
        assert res.handling_type == "quota_exceeded"

        # AI Orchestrator NEVER called (0 token/LLM spend)
        mock_orchestrator.orchestrate.assert_not_awaited()

        # Courtesy notification sent
        mock_send.assert_awaited_once()
        assert "molte richieste" in mock_send.await_args[0][4]

        # Escalated and finalized
        mock_deps["repo"].escalate_to_human.assert_awaited_once()
        mock_deps["repo"].try_mark_replied.assert_awaited_once_with(
            msg["id"], handling_type="quota_exceeded", organization_id=msg["organization_id"]
        )


@pytest.mark.asyncio
async def test_quota_exceeded_escalates_even_if_send_reply_fails(base_config, mock_deps):
    """Verifica che se l'invio del messaggio di cortesia fallisce (es. errore rete/Meta),
    l'escalation all'operatore umano avvenga comunque e il messaggio sia finalizzato come quota_exceeded.
    """
    mock_orchestrator = AsyncMock()

    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
        orchestrator=mock_orchestrator,
    )

    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "content_text": "Vorrei prenotare",
        "content": {"from": "+393401122334"},
        "canale": "whatsapp",
    }

    mock_deps["quota"].reserve.return_value = {"status": "quota_exceeded"}

    with patch("src.core.inbound.service.load_tenant_config") as mock_tc, \
         patch.object(inbound_svc, "_send_reply", new_callable=AsyncMock) as mock_send:
        mock_tc.return_value = MagicMock()
        mock_send.side_effect = RuntimeError("Meta API unreachable")

        res = await inbound_svc.process_message(msg)

        assert res.action == "handled"
        assert res.handling_type == "quota_exceeded"

        # AI never called
        mock_orchestrator.orchestrate.assert_not_awaited()

        # Send was attempted and failed
        mock_send.assert_awaited_once()

        # Escalation and message finalization still succeeded
        mock_deps["repo"].escalate_to_human.assert_awaited_once_with(
            str(msg["conversation_id"]), msg["organization_id"]
        )
        mock_deps["repo"].try_mark_replied.assert_awaited_once_with(
            msg["id"], handling_type="quota_exceeded", organization_id=msg["organization_id"]
        )


@pytest.mark.asyncio
async def test_quota_exceeded_marks_escalation_failed_on_escalate_error(base_config, mock_deps):
    """Se la transizione staff fallisce, conserva un marker retryable e non dichiara handled.
    """
    mock_orchestrator = AsyncMock()

    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
        orchestrator=mock_orchestrator,
    )

    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "content_text": "Vorrei info",
        "content": {"from": "+393401122334"},
        "canale": "whatsapp",
    }

    mock_deps["quota"].reserve.return_value = {"status": "quota_exceeded"}
    mock_deps["repo"].escalate_to_human.side_effect = RuntimeError("DB connection timeout during escalation")

    with patch("src.core.inbound.service.load_tenant_config") as mock_tc, \
         patch.object(inbound_svc, "_send_reply", new_callable=AsyncMock) as mock_send:
        mock_tc.return_value = MagicMock()
        mock_send.return_value = {"wam_id": "meta-quota-888"}

        res = await inbound_svc.process_message(msg)

        assert res.action == "error"
        assert res.handling_type == "escalation_failed"

        mock_deps["repo"].try_mark_replied.assert_not_awaited()
        mock_deps["repo"].record_processing_failure.assert_awaited_once_with(
            msg["id"], msg["organization_id"], "escalation_failed"
        )


@pytest.mark.asyncio
async def test_step11_heartbeat_cancelled_in_finally_scenario_5(base_config, mock_deps):
    """Verifica Scenario 5: Task zombie di heartbeat.
    Durante l'orchestrazione cognitiva (chiamata LLM potenzialmente lenta),
    un heartbeat_task background invia heartbeat al DB.
    Se l'orchestrazione fallisce o crasha con un'eccezione imprevista,
    il blocco finally DEVE cancellare il heartbeat_task garantendo 0 task zombie.
    """
    import asyncio

    heartbeat_task_ref = None

    class CrashingOrchestrator:
        async def orchestrate(self, req):
            # Cerca il task di heartbeat attivo nell'event loop
            nonlocal heartbeat_task_ref
            current = asyncio.current_task()
            all_tasks = asyncio.all_tasks()
            for t in all_tasks:
                if t is not current and not t.done():
                    heartbeat_task_ref = t
                    break
            # Simula un crash imprevisto durante l'inferenza LLM
            raise RuntimeError("Simulated LLM network failure")

    inbound_svc = InboundProcessingService(
        app_config=base_config,
        repo=mock_deps["repo"],
        service=mock_deps["service"],
        booking_service=mock_deps["booking_service"],
        orchestrator=CrashingOrchestrator(),
    )

    msg = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "content_text": "Test heartbeat cancellation",
        "content": {"from": "+393401122334"},
        "canale": "whatsapp",
    }

    with patch("src.core.inbound.service.load_tenant_config") as mock_tc:
        mock_tc.return_value = MagicMock()

        # Errori provider sono convertiti in un esito strutturato, ma il lease
        # heartbeat deve comunque essere cancellato.
        outcome = await inbound_svc.process_message(msg)
        assert outcome.action == "error"
        assert outcome.handling_type == "ai_generation_failed"

        # Il heartbeat task è stato cancellato nel finally
        assert heartbeat_task_ref is not None, "Heartbeat task was not detected"
        # In asyncio, task.cancel() sets cancelling state immediately and cancelled() once scheduled
        assert (
            (hasattr(heartbeat_task_ref, "cancelling") and heartbeat_task_ref.cancelling() > 0)
            or heartbeat_task_ref.cancelled()
            or heartbeat_task_ref.done()
        ), "Heartbeat task must be cancelled in finally block"
        # Yield to event loop to confirm clean termination
        await asyncio.sleep(0)
        assert heartbeat_task_ref.cancelled() or heartbeat_task_ref.done()

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "fresh", "replay", "legacy", "revoked", "old", "unassigned",
    "rollback", "guard_off", "flip_reserve", "flip_commit", "false_commit", "false_replay",
])
async def test_runtime_delivery_boundary(base_config, mock_deps, monkeypatch, mode):
    monkeypatch.setenv("MELPIS_AI_REL_RUNTIME_V2", "true")
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "true")
    repo, quota = mock_deps["repo"], mock_deps["quota"]
    msg = {
        "id": uuid.uuid4(), "organization_id": uuid.uuid4(), "conversation_id": uuid.uuid4(),
        "content_text": "A che ora aprite?", "content": {"from": "+393401122334"},
    }
    payload = {"risposta": "Alle 19.", "richiede_umano": False, "motivo": "",
               "categoria": "faq", "prenotazione": None}
    if mode.startswith("false_"):
        payload["risposta"] = "Abbiamo confermato il tavolo."
    final = SimpleNamespace(serialized=json.dumps(payload), knowledge_epoch=5)
    orch = AsyncMock()
    out = OrchestrationOutput(response_text="Alle 19.", richiede_umano=False, intent="faq", source="llm")
    out._quota_final = final
    orch.orchestrate.return_value = out
    svc = InboundProcessingService(app_config=base_config, repo=repo, service=mock_deps["service"],
                                   booking_service=mock_deps["booking_service"], orchestrator=orch)
    if mode == "legacy":
        svc.use_orchestrator = False
        svc.legacy_pipeline = AsyncMock()
        svc.legacy_pipeline.execute.return_value = SimpleNamespace(
            handled=True, richiede_umano=False, response_text="Alle 19.", quota_final=final,
            quota_exempt=False, intent_result=None,
        )
    if mode == "rollback":
        monkeypatch.setenv("MELPIS_AI_REL_RUNTIME_V2", "false")
    if mode == "guard_off":
        monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "false")
    if mode == "flip_commit":
        def commit(*args):
            monkeypatch.setenv("MELPIS_AI_REL_RUNTIME_V2", "false")
            return payload
        quota.commit.side_effect = commit
    replay_modes = {"replay", "old", "unassigned", "rollback", "guard_off", "flip_reserve", "false_replay"}
    if mode in replay_modes:
        repo.claim_message_for_processing.return_value["ai_reply_cache"] = {"text": "unsafe"}
        quota.reserve.return_value = {"status": "replay", "response": payload, "knowledge_epoch": 5}
        if mode not in {"old", "unassigned"}:
            quota.reserve.return_value["inbound_runtime"] = "v2"
    if mode == "flip_reserve":
        def reserve(*args):
            monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "false")
            return quota.reserve.return_value
        quota.reserve.side_effect = reserve
    blocked = mode in {"rollback", "guard_off", "flip_reserve", "flip_commit"}
    if blocked:
        # An invalid payload would fail canonical validation if reached.
        payload["booking_state_proposal"] = {}
        if mode != "flip_commit":
            payload["prenotazione"] = "invalid"
        svc._apply_committed_booking = AsyncMock()
    if mode == "unassigned":
        repo.escalate_to_human.return_value = None
    read = repo.pool.acquire.return_value.__aenter__.return_value.fetchrow
    read.return_value = {"knowledge_epoch": 5 if mode in {"fresh", "replay", "false_replay", "false_commit"} else 6}
    with patch("src.core.inbound.service.load_tenant_config"), \
         patch("src.core.documenti.access.snapshot_allows_rag", return_value=True), \
         patch("src.core.inbound.service.enqueue_escalation") as notify, \
         patch.object(svc, "_send_reply", new_callable=AsyncMock) as send:
        send.return_value = {"wam_id": "meta-1"}
        result = await svc.process_message(msg)
        mock_deps["service"].fast_path_match.assert_not_awaited()
        if blocked:
            svc._apply_committed_booking.assert_not_awaited()
            repo.save_outbound_dedup.assert_not_awaited()
        if mode in replay_modes:
            orch.orchestrate.assert_not_awaited()
            quota.commit.assert_not_awaited()
        if mode in {"fresh", "replay"}:
            assert result.handling_type == "ai_handled"
            assert send.await_args.args[4] == "Alle 19."
            assert read.await_args.args[1] == msg["organization_id"]
            repo.escalate_to_human.assert_not_awaited()
        else:
            if mode.startswith("false_"):
                quota.commit.assert_not_awaited()
                assert "Abbiamo confermato" not in send.await_args.args[4]
            else:
                send.assert_not_awaited()
            repo.escalate_to_human.assert_awaited_once_with(str(msg["conversation_id"]), msg["organization_id"])
            if mode == "unassigned":
                assert result.handling_type == "escalation_failed"
                notify.assert_not_called()
                repo.try_mark_replied.assert_not_awaited()
            else:
                assert result.richiede_umano
                notify.assert_called_once()

@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "legacy", "orchestrator"])
@pytest.mark.parametrize("english", [True, False])
async def test_runtime_handoff_retry_does_not_repeat_generation_or_notice(
    base_config, mock_deps, monkeypatch, failure, english,
):
    monkeypatch.setenv("MELPIS_AI_REL_RUNTIME_V2", "true")
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "true")
    repo, quota = mock_deps["repo"], mock_deps["quota"]
    msg = {
        "id": uuid.uuid4(), "organization_id": uuid.uuid4(), "conversation_id": uuid.uuid4(),
        "content_text": "Can you help me?" if english else "A che ora aprite?", "content": {"from": "+393401122334"},
    }
    ticket = {"ticket_status": "AI_ACTIVE"}
    repo.get_conversation.return_value = ticket

    async def assign(conversation_id, organization_id):
        assert (conversation_id, organization_id) == (str(msg["conversation_id"]), msg["organization_id"])
        ticket["ticket_status"] = "PENDING_STAFF"
        return ticket

    repo.escalate_to_human.side_effect = assign
    orch = AsyncMock()
    out = OrchestrationOutput(response_text="untrusted", richiede_umano=True, intent="faq", source="llm")
    out._quota_exempt = True
    orch.orchestrate.return_value = out
    svc = InboundProcessingService(app_config=base_config, repo=repo, service=mock_deps["service"],
                                   booking_service=mock_deps["booking_service"], orchestrator=orch)
    generate = orch.orchestrate
    if failure == "legacy":
        svc.use_orchestrator = False
        svc.legacy_pipeline = AsyncMock()
        generate = svc.legacy_pipeline.execute
    if failure:
        generate.side_effect = RuntimeError("untrusted")
    with patch("src.core.inbound.service.load_tenant_config"), \
         patch("src.core.inbound.service.enqueue_escalation") as notify, \
         patch.object(svc, "_send_reply", new_callable=AsyncMock) as send:
        send.return_value = {"wam_id": "meta-1"}
        for _ in range(2):
            assert (await svc.process_message(msg)).richiede_umano
        assert ticket["ticket_status"] == "PENDING_STAFF"
        notify.assert_called_once()
        send.assert_awaited_once()
        assert "untrusted" not in send.await_args.args[4]
        if failure:
            from src.core.inbound.service import HUMAN_WAIT_REPLY, HUMAN_WAIT_REPLY_EN
            assert send.await_args.args[4] == (HUMAN_WAIT_REPLY_EN if english else HUMAN_WAIT_REPLY)
        generate.assert_awaited_once()
        quota.release.assert_awaited_once()
        quota.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("epoch", [5, 6, None])
async def test_runtime_availability_read_only_delivery(base_config, mock_deps, monkeypatch, epoch):
    monkeypatch.setenv("MELPIS_AI_REL_RUNTIME_V2", "true")
    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "true")
    repo, quota = mock_deps["repo"], mock_deps["quota"]
    msg = {
        "id": uuid.uuid4(), "organization_id": uuid.uuid4(), "conversation_id": uuid.uuid4(),
        "content_text": "Is it available?", "content": {"from": "+393401122334"},
    }
    orch = AsyncMock()
    out = OrchestrationOutput(response_text="Available at 12:30.", richiede_umano=False,
                              source="deterministic_availability")
    out._knowledge_epoch = epoch
    orch.orchestrate.return_value = out
    svc = InboundProcessingService(app_config=base_config, repo=repo, service=mock_deps["service"],
                                   booking_service=mock_deps["booking_service"], orchestrator=orch)
    read = repo.pool.acquire.return_value.__aenter__.return_value.fetchrow
    read.return_value = {"knowledge_epoch": 5}
    with (
        patch("src.core.inbound.service.load_tenant_config"),
        patch("src.core.documenti.access.snapshot_allows_rag", return_value=True),
        patch("src.core.inbound.service.enqueue_escalation"),
        patch.object(svc, "_apply_committed_booking", new_callable=AsyncMock) as book,
        patch.object(svc, "_send_reply", new_callable=AsyncMock) as send,
    ):
        send.return_value = {"wam_id": "meta-1"}
        result = await svc.process_message(msg)
        quota.release.assert_awaited_once()
        quota.commit.assert_not_awaited()
        book.assert_not_awaited()
        repo.save_outbound_dedup.assert_not_awaited()
        if epoch == 5:
            assert result.handling_type == "ai_handled"
            assert send.await_args.args[4] == out.response_text
            repo.escalate_to_human.assert_not_awaited()
        else:
            assert result.richiede_umano
            send.assert_not_awaited()
            repo.escalate_to_human.assert_awaited_once_with(str(msg["conversation_id"]), msg["organization_id"])
