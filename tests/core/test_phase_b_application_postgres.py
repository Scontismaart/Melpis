"""Exercise the real inbound, prompt, provider ledger and outbound boundaries offline."""
import json
import uuid
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from eval.ai_reliability.phase_b.app_budget import AppTurnBudget
from eval.ai_reliability.phase_b.mission_budget import MissionBudgetError, PersistentMissionBudget
from src.core.commercial_ai_profile import load_commercial_openrouter_config
from eval.ai_reliability.phase_b.corpora import build_phase_b_cases, build_synthetic_corpora
from tests.core.test_commercial_ai_accounting_postgres import (
    _set_commercial_env, _set_tenant_cap, _mock_catalog, _chat_response, _receipt_payload,
)
from tests.core.test_phase_a_closure_postgres import (
    _block_external_network, _set_v2_flags, _setup_org, _make_inbound_service,
    _publish_doc, _create_inbound_msg, _unit_vec, TenantConfig,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id,answer,valid", [
    ("PB-SMK-01", "SRV-101 Piega capelli corti: 25 EUR, 30 min.", True),
    ("PB-SMK-01", "SRV-101 Piega capelli corti: 140 EUR, 30 min.", False),
    ("PB-SMK-02", "EST-202 Pulizia viso ultrasuoni: 68 EUR, 60 min.", True),
    ("PB-SMK-03", "SRV-101 Tagliando base utilitaria: 140 EUR, olio + filtro inclusi.", True),
    ("PB-PAIR-06", "FIT-101 Abbonamento Open Mensile: 59 EUR/mese, sala pesi + corsi.", True),
    ("PB-PAIR-06", "FIT-101 Abbonamento Open Mensile: 59 EUR/anno, sala pesi + corsi.", False),
    ("PB-PAIR-01", "Il 24 dicembre 2026 siamo aperti dalle 09:00 alle 14:00 per la Vigilia.", True),
    ("PB-PAIR-07", "Le 31 décembre 2026, nous serons ouverts de 08 h 30 à 15 h 00.", True),
    ("PB-PAIR-06", "The FIT-101 monthly membership (Abbonamento Open Mensile) costs 59 EUR per month and includes access to the weight room and classes.", True),
    ("PB-PAIR-08", "NEG-402 Lampada da tavolo Nordica (ottone): 79 EUR.", True),
])
async def test_application_smoke(pg_pool, monkeypatch, case_id, answer, valid, tmp_path):
    _block_external_network(monkeypatch)
    _set_v2_flags(monkeypatch)
    _set_commercial_env(monkeypatch, global_usd="1", max_cost="0.05")
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_MAX_PROMPT_TOKENS", "32768")
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    real_client = httpx.Client
    _mock_catalog(monkeypatch)
    repo, svc = _make_inbound_service(pg_pool, use_orchestrator=True)
    case = next(c for c in build_phase_b_cases() if c.case_id == case_id)
    tenant = build_synthetic_corpora()[case.organization_id]
    org, bp = await _setup_org(pg_pool, name=tenant.organization_name)
    bp.update(tipo_attivita=tenant.sector, verticale=tenant.sector, servizi_principali=[])
    await pg_pool.execute("UPDATE organizations SET business_profile=$2::jsonb WHERE id=$1", org, json.dumps(bp))
    _set_tenant_cap(monkeypatch, org, "1")
    from eval.ai_reliability.phase_b.fixtures import development_documents
    from tokenizers import Tokenizer, models, pre_tokenizers

    # This offline harness uses synthetic vectors. Exercise the adaptive
    # chunker with a matching local tokenizer without requiring MiniLM assets.
    tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    monkeypatch.setattr("src.core.documenti.chunking._local_tokenizer", lambda: tokenizer)
    for name, lines in development_documents(tenant):
        await _publish_doc(repo, org, name, lines)
    config = TenantConfig(organization_id=org, phone_number_id="pn", waba_id="test",
                          access_token="synthetic", business_profile=bp)
    monkeypatch.setattr("src.core.inbound.service.load_tenant_config", AsyncMock(return_value=config))
    monkeypatch.setattr("src.core.documenti.rag_context.vettorizza", Mock(return_value=[_unit_vec(0)]))
    monkeypatch.setattr("src.core.inbound.service.enqueue_escalation", Mock())
    send = AsyncMock(return_value={"wam_id": "test-out"})
    monkeypatch.setattr(svc, "_send_reply", send)
    calls = []
    budget = PersistentMissionBudget(tmp_path / "mission.json")
    guard = AppTurnBudget(budget, load_commercial_openrouter_config(),
                          phase=case.block, case_id=case.case_id, turn=0)
    gen_id = "gen-offline-" + uuid.uuid4().hex

    def reply(request):
        assert request.url.host == "eu.openrouter.ai"
        assert request.url.path.endswith("/chat/completions")
        assert "stop" not in json.loads(request.content)
        guard.before_send(request)
        assert budget.snapshot()["unreconciled_attempts"] == [str(guard.attempt)]
        with pytest.raises(MissionBudgetError):
            guard.before_send(request)
        calls.append(json.loads(request.content)["messages"])
        content = json.dumps(dict(risposta=answer, richiede_umano=False, motivo="", categoria="faq"))
        return _chat_response(gen_id=gen_id, content=content)

    async def transport(self, request):
        return reply(request)

    catalog_client = httpx.Client

    def fake_client(**kwargs):
        if "transport" in kwargs:
            kwargs["transport"] = httpx.MockTransport(reply)
            return real_client(**kwargs)
        return catalog_client(**kwargs)

    monkeypatch.setattr(httpx, "Client", fake_client)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    question = case.turns[0].user_message
    msg = await _create_inbound_msg(pg_pool, org, question)
    result = await svc.process_message(msg)
    events = await pg_pool.fetch("SELECT event_type FROM provider_attempt_evidence WHERE organization_id=$1", org)
    assert len(calls) == 1, (result, events)
    prompt = json.dumps(calls[0], ensure_ascii=False)
    anchor = {
        "PB-PAIR-01": "2026-12-24: aperto 09:00-14:00",
        "PB-PAIR-07": "2026-12-31: aperto 08:30-15:00",
        "PB-PAIR-06": "FIT-101 | Abbonamento Open Mensile | 59 EUR/mese",
    }.get(case_id, answer.split(":")[0].split(" ", 1)[1])
    assert question in prompt and anchor in prompt
    assert "dispatch_authorized" in [row["event_type"] for row in events]
    assert "provider_response_verified" in [row["event_type"] for row in events]
    assert result.action == "handled" and result.richiede_umano is not valid
    if not valid:
        ticket = await repo.get_conversation(str(msg["conversation_id"]), org)
        assert ticket["ticket_status"] == "PENDING_STAFF"
        assert all(("140" if case_id == "PB-SMK-01" else "59") not in item.args[4] for item in send.await_args_list)
    assert any(answer in item.args[4] for item in send.await_args_list) is valid
    assert await pg_pool.fetchval("SELECT messages_used_this_period FROM organizations WHERE id=$1", org) == int(valid)
    with pytest.raises(MissionBudgetError):
        await guard.settle(pg_pool, org)
    receipt = _receipt_payload(attempt_id=guard.attempt, gen_id=gen_id, cost=0.0005)
    settled = await repo.billing_repo.reconcile_commercial_openrouter_receipt(org, guard.attempt, receipt)
    assert settled["status"] == "reconciled"
    with pytest.raises(MissionBudgetError):
        await guard.settle(pg_pool, uuid.uuid4())
    assert (await guard.settle(pg_pool, org))["status"] == "reconciled"
    assert budget.snapshot()["unreconciled_attempts"] == []
    assert budget.snapshot()["settled_eur"] == "0.0007"


@pytest.mark.asyncio
@pytest.mark.parametrize("orchestrated", [True, False])
async def test_missing_tariff_opens_ticket_without_generation(pg_pool, monkeypatch, orchestrated):
    _block_external_network(monkeypatch)
    _set_v2_flags(monkeypatch)
    _set_commercial_env(monkeypatch, global_usd="1", max_cost="0.05")
    repo, svc = _make_inbound_service(pg_pool, use_orchestrator=orchestrated)
    org, bp = await _setup_org(pg_pool)
    _set_tenant_cap(monkeypatch, org, "1")
    await _publish_doc(repo, org, "Services", ["VX39 | Restauro | 90 minutes"])
    config = TenantConfig(organization_id=org, phone_number_id="pn", waba_id="test",
                          access_token="synthetic", business_profile=bp)
    monkeypatch.setattr("src.core.inbound.service.load_tenant_config", AsyncMock(return_value=config))
    monkeypatch.setattr("src.core.documenti.rag_context.vettorizza", Mock(return_value=[_unit_vec(0)]))
    monkeypatch.setattr("src.core.inbound.service.enqueue_escalation", Mock())
    monkeypatch.setattr(svc, "_send_reply", AsyncMock(return_value={"wam_id": "test-out"}))
    msg = await _create_inbound_msg(pg_pool, org, "Quanto costa il restauro VX39?")
    result = await svc.process_message(msg)
    assert result.richiede_umano
    ticket = await repo.get_conversation(str(msg["conversation_id"]), org)
    assert ticket["ticket_status"] == "PENDING_STAFF"
    assert not await pg_pool.fetchval(
        "SELECT count(*) FROM provider_attempt_evidence WHERE organization_id=$1", org,
    )


@pytest.mark.asyncio
async def test_recent_context_is_chronological_and_scoped(pg_pool):
    repo, _ = _make_inbound_service(pg_pool, use_orchestrator=True)
    org, _ = await _setup_org(pg_pool)
    other, _ = await _setup_org(pg_pool)
    first = await _create_inbound_msg(pg_pool, org, "first")
    conv = str(first["conversation_id"])
    for text in ("middle", "last"):
        await _create_inbound_msg(pg_pool, org, text, conv_id=first["conversation_id"])
    # Stable ordering even when the fixture uses a transaction-wide timestamp.
    await pg_pool.execute("""
        UPDATE messages SET created_at=clock_timestamp() - CASE content_text
            WHEN 'first' THEN interval '3 minutes' WHEN 'middle' THEN interval '2 minutes'
            ELSE interval '1 minute' END WHERE conversation_id=$1 AND organization_id=$2
    """, first["conversation_id"], org)
    assert [r["content_text"] for r in await repo.list_conversation_messages(org, conv, limit=2)] == [
        "first", "middle"]
    assert [r["content_text"] for r in await repo.list_conversation_messages(org, conv, limit=2, recent=True)] == [
        "middle", "last"]
    assert not await repo.list_conversation_messages(other, conv, limit=2, recent=True)
