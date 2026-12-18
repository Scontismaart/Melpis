"""Exercise the real inbound, prompt, provider ledger and outbound boundaries offline."""
import json
import uuid
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from eval.ai_reliability.phase_b.corpora import build_phase_b_cases, build_synthetic_corpora
from tests.core.test_commercial_ai_accounting_postgres import (
    _set_commercial_env, _set_tenant_cap, _mock_catalog, _chat_response,
)
from tests.core.test_phase_a_closure_postgres import (
    _block_external_network, _set_v2_flags, _setup_org, _make_inbound_service,
    _publish_doc, _create_inbound_msg, _unit_vec, TenantConfig,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_application_smoke(pg_pool, monkeypatch, valid):
    _block_external_network(monkeypatch)
    _set_v2_flags(monkeypatch)
    _set_commercial_env(monkeypatch, global_usd="1", max_cost="0.05")
    monkeypatch.setenv("OPENROUTER_COMMERCIAL_MAX_PROMPT_TOKENS", "32768")
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    real_client = httpx.Client
    _mock_catalog(monkeypatch)
    repo, svc = _make_inbound_service(pg_pool, use_orchestrator=True)
    case = build_phase_b_cases()[0]
    tenant = build_synthetic_corpora()[case.organization_id]
    org, bp = await _setup_org(pg_pool, name=tenant.organization_name)
    _set_tenant_cap(monkeypatch, org, "1")
    doc = tenant.documents[0]
    await _publish_doc(repo, org, doc.name, doc.content.splitlines())
    config = TenantConfig(organization_id=org, phone_number_id="pn", waba_id="test",
                          access_token="synthetic", business_profile=bp)
    monkeypatch.setattr("src.core.inbound.service.load_tenant_config", AsyncMock(return_value=config))
    monkeypatch.setattr("src.core.documenti.rag_context.vettorizza", Mock(return_value=[_unit_vec(0)]))
    monkeypatch.setattr("src.core.inbound.service.enqueue_escalation", Mock())
    send = AsyncMock(return_value={"wam_id": "test-out"})
    monkeypatch.setattr(svc, "_send_reply", send)
    calls = []
    answer = "SRV-101 Piega capelli corti: 25 EUR, 30 min."

    if not valid:
        answer = "SRV-101 Piega capelli corti: 140 EUR, 30 min."

    def reply(request):
        assert request.url.host == "eu.openrouter.ai"
        assert request.url.path.endswith("/chat/completions")
        calls.append(json.loads(request.content)["messages"])
        content = json.dumps(dict(risposta=answer, richiede_umano=False, motivo="", categoria="faq"))
        return _chat_response(gen_id="gen-offline-" + uuid.uuid4().hex, content=content)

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
    assert question in prompt and "Piega capelli corti" in prompt
    assert "dispatch_authorized" in [row["event_type"] for row in events]
    assert "provider_response_verified" in [row["event_type"] for row in events]
    assert result.action == "handled" and result.richiede_umano is not valid
    if not valid:
        ticket = await repo.get_conversation(str(msg["conversation_id"]), org)
        assert ticket["ticket_status"] == "PENDING_STAFF"
        assert all("140" not in item.args[4] for item in send.await_args_list)
    assert any(answer in item.args[4] for item in send.await_args_list) is valid
    assert await pg_pool.fetchval("SELECT messages_used_this_period FROM organizations WHERE id=$1", org) == int(valid)
