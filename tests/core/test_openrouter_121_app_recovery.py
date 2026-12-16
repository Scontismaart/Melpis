"""Offline rehearsal of the authentic #121 B3–B4 protocol.

Run against the repository's disposable PostgreSQL fixture. Real router,
CrewAI, authorization, A04/A03 and recovery run with an offline provider.
"""

import asyncio
import json
import runpy
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from jwt.algorithms import ECAlgorithm

_MODEL = "fixture-vendor/fixture-chat:free"
_PIN = "fixture-upstream/fp8"
_PROVIDER = "Fixture Upstream"
_API_KEY = "fixture-openrouter-key-only"
_PAID_MODEL = "openai/gpt-oss-120b"
_PAID_PIN = "amazon-bedrock/eu-west-1"
_PAID_PROVIDER = "Amazon Bedrock"
_PAID_API_KEY = "fixture-openrouter-eu-test-key-only"
_GENERATION_ID = "gen-fixture-121"
_REQUEST_ID = "req-fixture-121"
_NULL_AUX = (
    "native_tokens_completion_images", "num_fetches", "num_input_audio_prompt",
    "num_media_prompt", "num_search_results",
)
_STREAMED = {"renew_stream_true": "true", "renew_stream_null": "null", "renew_stream_missing": "missing"}
_EPOCH5 = (*_STREAMED, "renew_stream_parent", "renew_stream_404")
_INVALID_HISTORY = {"renew_worker", "renew_prior", "renew_marker", "renew_next_foreign", "renew_stream_parent"}
_NEXT = ("renew_next", "renew_next_foreign", "renew_next_rejected", "renew_next_chat", *_EPOCH5)
_SUCCESS = {"bounded", "recover", "concurrent", "renew", "renew_next", *_STREAMED}
_RENEWALS = (
    *_NEXT, "renew_cancel", "renew_multi", "renew", "renew_404", "renew_price", "renew_chat_cost", "renew_cache", "renew_extra",
    "renew_missing", "renew_tier", "renew_rollback", "renew_worker", "renew_prior", "renew_marker",
)


def _wire_response(payload, *, headers=None, status=200):
    return httpx.Response(
        status, stream=httpx.ByteStream(json.dumps(payload).encode()), headers=headers,
    )


async def _ledger(pool, organization_id):
    attempt = await pool.fetchrow(
        """SELECT u.id, u.metadata, r.generation_id, r.dispatch_state, r.lease_epoch
             FROM usage_events u JOIN provider_attempt_runtime r
               ON r.organization_id=u.organization_id AND r.attempt_id=u.id
            WHERE u.organization_id=$1 AND u.event_type='system.provider_attempt'""",
        organization_id,
    )
    quota = await pool.fetchrow(
        """SELECT u.id, u.metadata->>'state' AS state, s.status, s.response
             FROM usage_events u JOIN simulation_requests s
               ON s.organization_id=u.organization_id AND s.request_id=u.id
            WHERE u.organization_id=$1 AND u.event_type='system.quota_reservation'
              AND ($2::text IS NULL OR u.id::text=$2)""",
        organization_id, json.loads(attempt["metadata"])["context"]["quota_operation_id"] if attempt else None,
    )
    organization = await pool.fetchrow(
        """SELECT ai_accounting_blocked, messages_used_this_period
             FROM organizations WHERE id=$1""",
        organization_id,
    )
    return attempt, quota, organization


async def _fixture_expired_second_claim(pool, org_id, attempt_id, scenario):
    """Recreate the already spent, pre-policy window on a disposable DB only."""
    worker = uuid.uuid4()
    async with pool.acquire() as conn, conn.transaction():
        old = await conn.fetchval(
            """SELECT worker_id FROM provider_attempt_runtime
               WHERE organization_id=$1 AND attempt_id=$2 AND lease_epoch=2
                 AND dispatch_state='uncertain' AND lease_expires_at<=now() FOR UPDATE""",
            org_id, attempt_id,
        )
        assert old is not None
        await conn.execute(
            """INSERT INTO provider_attempt_evidence
               (id, organization_id, attempt_id, worker_id, lease_epoch, event_type, details)
               VALUES ($1,$2,$3,$4,2,'worker_fenced',$5::jsonb),
                      ($6,$2,$3,$7,3,'recovery_claimed',$8::jsonb)""",
            uuid.uuid4(), org_id, attempt_id, old, json.dumps({"new_epoch": 3}),
            uuid.uuid4(), worker if scenario != "renew_worker" else uuid.uuid4(),
            json.dumps({"provider": "openrouter", "recovery_only": scenario != "renew_marker",
                        "prior_epoch": 1 if scenario == "renew_prior" else 2}),
        )
        await conn.execute(
            """UPDATE provider_attempt_runtime SET worker_id=$3, lease_epoch=3, updated_at=now()
               WHERE organization_id=$1 AND attempt_id=$2""", org_id, attempt_id, worker,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("paid", "scenario"),
    [(False, "recover"), (True, "recover"), (True, "missing_permit"), (True, "revoked"),
     (True, "rollback"), (True, "uncertified"), (True, "changed_key"), (True, "over_budget"),
     (True, "zero_cost"), (True, "missing_cost"), (True, "wrong_region"),
     (True, "wrong_endpoint"), (True, "missing_endpoint"), (True, "wrong_tier"),
     (True, "wrong_provider_organization"), (True, "concurrent"), (True, "http_400"), (True, "no_tier"), (True, "bounded"),
     *((True, case) for case in _RENEWALS)],
    ids=["free", "eu-paid-test", "eu-no-permit", "eu-revoked-owner", "eu-audit-rollback",
         "eu-uncertified-bound", "eu-changed-key", "eu-over-budget", "eu-zero-cost",
         "eu-missing-cost", "eu-wrong-region", "eu-wrong-endpoint", "eu-missing-endpoint",
         "eu-wrong-tier", "eu-wrong-provider-organization", "eu-concurrent", "eu-http-400", "eu-no-tier", "eu-bounded",
         *("eu-" + case.replace("_", "-") for case in _RENEWALS)],
)
async def test_openrouter_recovery_through_authenticated_simulator(
    pg_pool, repo, sample_org, other_org, monkeypatch, paid, scenario, tmp_path,
):
    from src.api.routes import simulator
    from src.core import provider_accounting
    from src.core.auth import dependencies
    from src.core.billing import routes as billing_routes
    from src.core.receptionist.conversation_orchestrator import ConversationOrchestrator

    org_id = sample_org["id"]
    if scenario == "bounded":
        monkeypatch.setenv("MELPIS_AI_SPEND_MODE", "bounded")
        monkeypatch.setenv("MELPIS_AI_GLOBAL_USD", "0.0100046")
        monkeypatch.setenv("MELPIS_AI_TENANT_USD_" + org_id.hex.upper(), "0.0100046")
    workspace_id = str(uuid.uuid4())
    provider_organization_id = "org_fixture_121"
    auth_user_id = uuid.uuid4()
    outsider_id = uuid.uuid4()
    for member_org, member_id in [(org_id, auth_user_id), (other_org["id"], outsider_id)]:
        await pg_pool.execute(
            "INSERT INTO auth.users(id,email) VALUES($1,$2)",
            member_id, f"{member_id}@example.test",
        )
        await pg_pool.execute(
            """INSERT INTO organization_memberships(organization_id,user_id,ruolo,joined_at)
               SELECT $1,id,'owner',now() FROM user_profiles WHERE auth_user_id=$2""",
            member_org, member_id,
        )
    await pg_pool.execute(
        """UPDATE organizations SET subscription_status='trialing', subscription_id=NULL,
                  trial_start=now()-interval '1 hour', trial_end=now()+interval '6 days',
                  messages_limit=500, messages_used_this_period=7, business_profile=$2::jsonb
            WHERE id=$1""",
        org_id, json.dumps({
            "nome": "Centro estetico sintetico", "tipo_attivita": "centro_estetico",
            "verticale": "centro_estetico", "orari": "09:00-18:00",
        } if paid else {"nome_attivita": "Pizzeria sintetica", "tipo_attivita": "ristorante",
                       "citta": "Roma", "orari_apertura": "18:00–22:00"}),
    )
    config = {
        "SUPABASE_URL": "https://auth.example.test",
        "SUPABASE_JWT_AUD": "authenticated",
        "RATE_LIMIT_BACKEND": "memory",
        "DEMO_MODE": "false",
        "APP_ENV": "test",
        "SANDBOX_ONLY": "true",
        "AI_PROVIDER": "openrouter",
        "AI_MODEL": f"openrouter/{_MODEL}",
        "AI_MODEL_CHEAP": "",
        "AI_MODEL_PREMIUM": "",
        "AI_MODEL_FALLBACKS": "",
        "AI_BASE_URL": "",
        "OPENROUTER_APPROVED_UPSTREAM": _PIN,
        "OPENROUTER_API_KEY": _API_KEY,
        "LLM_COST_POLICY": "free_only",
    }
    for key, value in config.items():
        monkeypatch.setenv(key, value)

    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(private_key.public_key()))
    jwk.update(kid="fixture-121", alg="ES256", use="sig")

    async def jwks():
        return [jwk]

    def bearer(aal, *, actor_id=auth_user_id):
        now = int(time.time())
        payload = {
            "sub": str(actor_id), "aud": "authenticated",
            "iss": f"{config['SUPABASE_URL']}/auth/v1", "iat": now,
            "exp": now + 600, "aal": aal,
            "amr": [{"method": "totp", "timestamp": now}] if aal == "aal2" else [],
        }
        token = jwt.encode(payload, private_key, algorithm="ES256", headers={"kid": jwk["kid"]})
        return {"Authorization": f"Bearer {token}"}

    monkeypatch.setattr(dependencies, "_get_supabase_jwks", jwks)
    monkeypatch.setattr(provider_accounting, "_PROVIDER_LEASE_SECONDS", 3)

    wire_model = _PAID_MODEL if paid else _MODEL
    upstream = _PAID_PIN if paid else _PIN
    provider_name = _PAID_PROVIDER if paid else _PROVIDER
    provider_key = _PAID_API_KEY if paid else _API_KEY
    provider_host = "eu.openrouter.ai" if paid else "openrouter.ai"
    data_region = "europe" if paid else "global"
    renewal = scenario in _RENEWALS
    reported_cost = 0.0000047 if scenario in ("renew_price", "renew_chat_cost", "renew_next_chat") else 0.0000046 if paid else 0
    recovered_cost = {"over_budget": 0.002501, "zero_cost": 0, "renew_chat_cost": 0.0000046, "renew_next_chat": 0.0000046}.get(
        scenario, reported_cost,
    )
    prices = {
        "prompt": "0.00000018" if paid else "0",
        "completion": "0.00000070" if paid else "0",
        **({} if paid else {"request": "0"}),
    }
    endpoint = {
        "model_id": wire_model, "tag": upstream, "provider_name": provider_name, "status": 0,
        "pricing": prices,
        "supported_parameters": ["temperature", "max_tokens", "stop"] + ([] if paid else ["response_format"]),
    }
    model = {
        "id": wire_model, "canonical_slug": wire_model, "pricing": prices,
        "endpoints": ["/api/v1/chat/completions"],
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
    }
    generation_requests = []
    recovery_requests = []
    catalog_requests = []
    unexpected_requests = []
    generation_created_at = None

    def provider(request):
        if request.url.host != provider_host or request.headers.get("authorization") != f"Bearer {provider_key}":
            unexpected_requests.append((request.method, request.url.host))
            raise AssertionError("Unexpected external request in offline rehearsal")
        path = request.url.path
        if request.method == "GET":
            if paid and path == "/api/v1/key":
                catalog_requests.append(path)
                return _wire_response({"data": {
                    "workspace_id": workspace_id,
                    "organization_id": ("org_other" if scenario == "wrong_provider_organization"
                                        else provider_organization_id),
                    "limit_reset": None, "limit": 0.01,
                    "limit_remaining": 0.01, "usage": 0, "byok_usage": 0,
                    "is_management_key": False, "is_free_tier": False,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                }})
            if path == "/api/v1/models/user":
                catalog_requests.append(path)
                return _wire_response({"data": [model]})
            if path == f"/api/v1/models/{wire_model}/endpoints":
                catalog_requests.append(path)
                return _wire_response({"data": {"id": wire_model, "endpoints": [endpoint]}})
            if path == "/api/v1/endpoints/zdr":
                catalog_requests.append(path)
                return _wire_response({"data": [{**endpoint, "safety_retention": False}]})
            if path == "/api/v1/generation":
                recovery_requests.append(request.url.params.get("id"))
                assert recovery_requests == [_GENERATION_ID] * len(recovery_requests)
                assert len(recovery_requests) <= (2 if renewal else 1)
                if scenario == "renew_cancel" and len(recovery_requests) == 2:
                    class Interrupted(httpx.AsyncByteStream):
                        async def __aiter__(self):
                            yield b'{"private":"private@example.test"'
                            raise asyncio.CancelledError

                    return httpx.Response(200, stream=Interrupted())
                if scenario in {"renew_404", "renew_stream_404"} and len(recovery_requests) == 2:
                    return _wire_response({"error": {"code": 404}}, status=404)
                if scenario == "http_400":
                    return _wire_response({"data": {
                        "id": _GENERATION_ID, "finish_reason": "error",
                        "provider_name": provider_name,
                    }})
                receipt = {
                    "id": _GENERATION_ID, "request_id": _REQUEST_ID,
                    "external_user": generation_requests[0]["user"], "model": wire_model,
                    "provider_name": provider_name,
                    "data_region": "global" if scenario == "wrong_region" else data_region,
                    "workspace_id": workspace_id, "cancelled": False, "streamed": False,
                    "native_tokens_cached": 0, "native_tokens_completion_images": 0,
                    "num_fetches": 0, "num_input_audio_prompt": 0, "num_media_completion": 0,
                    "num_media_prompt": 0, "num_search_results": 0,
                    "provider_responses": [{
                        "status": 200, "provider_name": provider_name, "is_byok": False,
                        "model_permaslug": wire_model,
                        **({"endpoint_id": "wrong" if scenario == "wrong_endpoint" else
                            "eda49f69-50b8-4385-9ecd-8452c15a8253"} if scenario != "missing_endpoint" else {}),
                    }],
                    "service_tier": None if renewal else {
                        "wrong_tier": "priority", "concurrent": None, "no_tier": None,
                    }.get(scenario, "default"),
                    "is_byok": False,
                    "created_at": generation_created_at, "latency": 27, "finish_reason": "stop",
                    "native_tokens_prompt": 10, "native_tokens_completion": 4,
                    "native_tokens_reasoning": 1,
                    **({"total_cost": recovered_cost} if scenario != "missing_cost" else {}),
                }
                if renewal and len(recovery_requests) == 2:
                    receipt.update(dict.fromkeys(_NULL_AUX))
                    receipt.update(cache_discount=None, web_search_engine=None)
                    receipt.update({
                        "renew_next": {"streamed": None, "upstream_inference_cost": 0.000001, "latency": None,
                                       "upstream_inference_prompt_cost": 0.00000179,
                                       "upstream_inference_completions_cost": 0.00000281},
                        "renew_next_chat": {"upstream_inference_cost": 0.000001, "latency": None},
                        "renew_next_rejected": {"upstream_inference_cost": 0.000001,
                                                "upstream_inference_request_cost": 0.000001},
                        "renew_extra": {"num_fetches": 1}, "renew_cache": {"native_tokens_cached": None},
                        "renew_tier": {"service_tier": "priority"},
                    }.get(scenario, {}))
                    if scenario in _STREAMED:
                        if _STREAMED[scenario] == "missing":
                            del receipt["streamed"]
                        else:
                            receipt["streamed"] = True if _STREAMED[scenario] == "true" else None
                    if scenario == "renew_multi":
                        receipt.update(upstream_inference_cost=0.000001,
                                       upstream_inference_request_cost=0.000002,
                                       billed_duration_ms=15, latency="private@example.test",
                                       unknown_field="sensitive content")
                    if scenario == "renew_missing":
                        del receipt["num_media_prompt"]
                return _wire_response({"data": receipt})
        if request.method == "POST" and path == "/api/v1/chat/completions":
            assert request.headers.get("x-openrouter-metadata") == "enabled"
            assert request.headers.get("x-openrouter-cache") == ("false" if paid else None)
            generation_requests.append(json.loads(request.content))
            assert len(generation_requests) == 1
            if scenario == "http_400":
                return _wire_response({
                    "id": _GENERATION_ID,
                    "error": {"code": 400, "message": "synthetic@example.test",
                              "metadata": {"error_type": "invalid_request", "raw": "private provider text"}},
                    "openrouter_metadata": {"attempt": 1, "pipeline": [{"data": "private pipeline text"}]},
                }, status=400, headers={
                    "content-type": "application/json", "x-request-id": _REQUEST_ID,
                })
            return _wire_response({
                "id": _GENERATION_ID, "request_id": _REQUEST_ID, "model": wire_model,
                "service_tier": "default" if scenario == "concurrent" else None,
                "provider": provider_name, "choices": [{"finish_reason": "stop", "message": {
                    "content": "La risposta sintetica non deve essere riprodotta.",
                }}], "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                                "total_tokens": 14, "cost": reported_cost, "is_byok": False},
            }, headers={"x-generation-id": _GENERATION_ID, "x-request-id": _REQUEST_ID})
        unexpected_requests.append((request.method, path))
        raise AssertionError("Unexpected route in offline rehearsal")

    # Restrict both possible CrewAI transport paths, keeping their actual client
    # validation, payload construction and accounting in place.
    def sync_transport(_transport, request):
        return provider(request)

    async def async_transport(_transport, request):
        await request.aread()
        if scenario == "revoked" and request.url.path == "/api/v1/generation":
            await pg_pool.execute(
                """DELETE FROM organization_memberships WHERE organization_id=$1
                    AND user_id=(SELECT id FROM user_profiles WHERE auth_user_id=$2)""",
                org_id, auth_user_id,
            )
        return provider(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync_transport)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_transport)

    saved_identity = provider_accounting.ProviderAccountingContext.record_provider_ids
    interruptions = []

    async def interrupt_after_durable_identity(context, attempt, **ids):
        result = await saved_identity(context, attempt, **ids)
        if ids.get("generation_id") == _GENERATION_ID and (not interruptions or not paid):
            interruptions.append(attempt.attempt_id)
            if not paid:
                raise RuntimeError("offline rehearsal interruption after durable generation identity")
        return result

    monkeypatch.setattr(provider_accounting.ProviderAccountingContext, "record_provider_ids",
                        interrupt_after_durable_identity)
    app = FastAPI()
    app.include_router(simulator.router)
    app.include_router(billing_routes.router)
    app.state.repo = repo
    if paid:
        from src.core import openrouter_paid_test

        contract = openrouter_paid_test.OpenRouterPaidTest(
            organization_id=org_id, owner_auth_user_id=auth_user_id,
            run_id=uuid.uuid4(), workspace_id=workspace_id, api_key=provider_key,
            experimental=scenario != "uncertified",
            provider_organization_id=provider_organization_id,
        )
        app.state.openrouter_paid_test = contract
        app.state.orchestrator = ConversationOrchestrator(billing_repo=repo.billing_repo, paid_test=contract)
    else:
        app.state.orchestrator = ConversationOrchestrator(billing_repo=repo.billing_repo)
    if scenario in ("rollback", "renew_rollback"):
        from src.core.db.repositories.billing_repo import BillingRepository

        record_audit = BillingRepository._audit_provider_recovery

        async def fail_terminal_audit(conn, org, attempt, actor, member, action, details):
            if action == "provider_attempt.reconciled":
                raise RuntimeError("offline rehearsal interruption before transactional audit")
            return await record_audit(conn, org, attempt, actor, member, action, details)

        monkeypatch.setattr(BillingRepository, "_audit_provider_recovery", staticmethod(fail_terminal_audit))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        async def submit_message():
            return await client.post("/api/messaggio", headers={
                **bearer("aal2" if paid else "aal1"), "Idempotency-Key": str(uuid.uuid4()),
            }, json={"testo": "Quali sono i vostri orari?", "id_conversazione": str(uuid.uuid4())})

        if scenario == "concurrent":
            initial, competing = await asyncio.gather(submit_message(), submit_message())
            assert {initial.status_code, competing.status_code} <= {502, 503}
        else:
            initial = await submit_message()
            assert initial.status_code == 502, initial.text
        if scenario in {"uncertified", "wrong_provider_organization"}:
            assert generation_requests == recovery_requests == interruptions == unexpected_requests == []
            assert set(catalog_requests) == (set() if scenario == "uncertified" else {"/api/v1/key"})
            attempt, quota, organization = await _ledger(pg_pool, org_id)
            assert attempt is None and quota["state"] == "released" and quota["response"] is None
            assert dict(organization) == {"ai_accounting_blocked": False, "messages_used_this_period": 7}
            return
        assert len(interruptions) == (0 if scenario == "http_400" else 1)
        prior, quota, org = await _ledger(pg_pool, org_id)
        sent, = generation_requests
        assert sent["model"] == wire_model
        assert sent["user"] == str(prior["id"])
        assert "models" not in sent
        preferences = sent["provider"]
        assert preferences["only"] == [upstream]
        assert preferences["allow_fallbacks"] is False
        assert preferences["data_collection"] == "deny"
        assert preferences["zdr"] is True
        assert preferences["require_parameters"] is True
        assert preferences["max_price"] == {
            "prompt": 0.18 if paid else 0, "completion": 0.70 if paid else 0, "request": 0, "image": 0,
        }
        if paid:
            assert not {"response_format", "stop"} & sent.keys()
            assert [message["role"] for message in sent["messages"]] == ["system", "system", "user"]
            assert sent["messages"][0]["content"].startswith("Return one JSON object matching: ")
            assert "RispostaOutput" in sent["messages"][0]["content"]
            assert sent["service_tier"] == "default"
            assert not {"tools", "plugins", "web_search_options"} & sent.keys()
            assert 0 < sent["max_tokens"] <= 1000
        else:
            assert "service_tier" not in sent
        assert recovery_requests == []
        assert prior["generation_id"] == _GENERATION_ID
        if interruptions:
            assert prior["id"] == interruptions[0]
        assert prior["dispatch_state"] == "uncertain"
        prior_metadata = json.loads(prior["metadata"])
        assert prior_metadata["accounting_status"] == "unresolved"
        if scenario == "http_400":
            assert prior_metadata["provider_request_id"] == _REQUEST_ID
            assert prior_metadata["provider_http_error"] == {
                "status": 400, "body_state": "json", "error_status": 400,
                "reason": None, "identifier_conflict": False, "error_type": "invalid_request",
                "routing_attempt": 1,
            }
            details = await pg_pool.fetchval(
                """SELECT details FROM provider_attempt_evidence
                   WHERE organization_id=$1 AND attempt_id=$2 AND event_type='provider_failure_uncertain'""",
                org_id, prior["id"],
            )
            assert json.loads(details)["provider_http_error"] == prior_metadata["provider_http_error"]
            for secret in ("synthetic@example.test", "private provider text", "private pipeline text"):
                assert secret not in prior["metadata"] and secret not in details
        route_key = "openrouter_paid_test_route" if paid else "openrouter_free_route"
        route = prior_metadata[route_key]
        assert route["upstream"] == upstream
        assert provider_key not in prior["metadata"]
        if paid:
            assert route["owner_auth_user_id"] == str(auth_user_id)
            assert route["workspace_id"] == workspace_id
            assert route["experimental"] is True
            assert prior_metadata.get("controlled_fault", False) is (scenario != "http_400")
            assert route["run_id"] == str(contract.run_id)
            assert route["max_cost_usd"] == "0.01"
            reserve = Decimal(route["reserved_cost_usd"])
            assert route["max_prompt_tokens"] == 10_000
            assert reserve == Decimal("0.0018") + Decimal("0.00000070") * sent["max_tokens"]
            assert 0 < reserve <= Decimal("0.00250")
        assert dict(org) == {"ai_accounting_blocked": True, "messages_used_this_period": 7}
        assert quota["state"] == "reserved" and quota["status"] == "reserved" and quota["response"] is None

        # Use the persistent shorter test lease and its actual DB clock.
        expiration = await pg_pool.fetchrow(
            """SELECT u.created_at, greatest(extract(epoch FROM r.lease_expires_at-now()),0) AS wait
                 FROM usage_events u JOIN provider_attempt_runtime r ON r.attempt_id=u.id
                WHERE u.organization_id=$1 AND u.id=$2""",
            org_id, prior["id"],
        )
        generation_created_at = expiration["created_at"].isoformat()
        assert 0 <= expiration["wait"] <= 3
        await asyncio.sleep(float(expiration["wait"]) + 0.1)
        recovery_url = f"/api/billing/provider-attempts/{prior['id']}/recover"
        outsider = await client.post(recovery_url, headers=bearer("aal2", actor_id=outsider_id))
        if outsider.status_code == 200:
            assert outsider.json() == {"state": "unavailable"}
        else:
            assert outsider.status_code in {403, 404, 409}, outsider.text
        denied = await client.post(recovery_url, headers=bearer("aal1"))
        assert denied.status_code == 403
        assert recovery_requests == []
        if scenario == "missing_permit":
            app.state.openrouter_paid_test = None
        if scenario == "changed_key":
            app.state.openrouter_paid_test = replace(contract, api_key="fixture-openrouter-key-rotated")
        recovered = await client.post(recovery_url, headers=bearer("aal2"))
        if renewal:
            assert recovered.status_code == 503
            assert recovery_requests == [_GENERATION_ID]
            assert (await _ledger(pg_pool, org_id))[0]["lease_epoch"] == 2
            await pg_pool.execute(
                """UPDATE provider_attempt_runtime SET lease_expires_at=now()-interval '1 second'
                   WHERE organization_id=$1 AND attempt_id=$2""", org_id, prior["id"],
            )
            old_permit = replace(contract, recovery_only=(prior["id"], _GENERATION_ID))
            permit = replace(old_permit, receipt_policy="text-cost-v1")
            # The previous epoch-2 grant has expired. Even the new grant
            # cannot manufacture the missing epoch-3 claim.
            for scope in (contract, old_permit, permit):
                app.state.openrouter_paid_test = scope
                assert (await client.post(recovery_url, headers=bearer("aal2"))).status_code == 409
            await _fixture_expired_second_claim(pg_pool, org_id, prior["id"], scenario)
            previous_epoch = 3
            if scenario in _NEXT:
                # The isolated fixture has a consumed, expired claim. No real grant is created.
                previous_epoch = 5 if scenario in _EPOCH5 else 4
                parent = None
                for epoch in range(4, previous_epoch + 1):
                    details = {
                        "prior_epoch": epoch - 1, "receipt_policy": "text-cost-v1" if epoch == 4 else "text-cost-v2",
                        "recovery_only": True, "provider": "openrouter",
                        "generation_id": "gen-other" if scenario == "renew_next_foreign" else _GENERATION_ID,
                    }
                    if epoch == 5:
                        details["parent_worker"] = str(uuid.uuid4() if scenario == "renew_stream_parent" else parent)
                    parent = uuid.uuid4()
                    await pg_pool.execute(
                        """INSERT INTO provider_attempt_evidence
                           (id,organization_id,attempt_id,worker_id,lease_epoch,event_type,details)
                           VALUES ($1,$2,$3,$4,$5,'recovery_claimed',$6::jsonb)""",
                        uuid.uuid4(), org_id, prior["id"], parent, epoch, json.dumps(details),
                    )
                await pg_pool.execute(
                    """UPDATE provider_attempt_runtime SET worker_id=$3, lease_epoch=$4, updated_at=now()
                       WHERE organization_id=$1 AND attempt_id=$2""", org_id, prior["id"], parent, previous_epoch,
                )
                with pytest.raises(RuntimeError):
                    replace(permit, recovery_parent=parent)
                with pytest.raises(RuntimeError):
                    replace(permit, receipt_policy="text-cost-v2")
                for denied_scope in (permit, replace(permit, recovery_parent=uuid.uuid4(), receipt_policy="text-cost-v2")):
                    app.state.openrouter_paid_test = denied_scope
                    assert (await client.post(recovery_url, headers=bearer("aal2"))).status_code == 409
                permit = replace(permit, recovery_parent=parent, receipt_policy="text-cost-v2")
                if previous_epoch == 5:
                    # Even with the correct worker, an older permit cannot authorize the next claim.
                    for denied_scope in (permit, replace(permit, recovery_epoch=5, recovery_parent=uuid.uuid4())):
                        app.state.openrouter_paid_test = denied_scope
                        assert (await client.post(recovery_url, headers=bearer("aal2"))).status_code == 409
                    permit = replace(permit, recovery_epoch=5)
            for scope in (contract, old_permit, replace(permit, recovery_only=(prior["id"], "gen-wrong")),
                          replace(permit, recovery_only=(uuid.uuid4(), _GENERATION_ID)),
                          replace(permit, api_key="fixture-openrouter-key-rotated")):
                app.state.openrouter_paid_test = scope
                assert (await client.post(recovery_url, headers=bearer("aal2"))).status_code == 409
            app.state.openrouter_paid_test = permit
            assert (await client.post(recovery_url, headers=bearer("aal1"))).status_code == 403
            assert recovery_requests == [_GENERATION_ID]
            runner = Path(__file__).resolve().parents[2] / "scripts" / "openrouter_121_experiment.py"
            runner_api = runpy.run_path(str(runner))
            recover_with_checkpoint = runner_api["recover_with_checkpoint"]

            if scenario == "renew_cancel":
                recovered = None
                with pytest.raises(asyncio.CancelledError):
                    await recover_with_checkpoint(app, prior["id"], bearer("aal2"), tmp_path)
            else:
                recovered = await recover_with_checkpoint(app, prior["id"], bearer("aal2"), tmp_path)
            saved = (tmp_path / "recovery-diagnostic.json").read_text(encoding="utf-8")
            checkpoint = json.loads(saved)
            assert checkpoint["http"] == (recovered.status_code if recovered is not None else None)
            assert checkpoint["readback"] == "pending"
            assert checkpoint["lookup"] == permit.lookup_diagnostics
            assert not any(value in saved for value in (
                "private@example.test", "sensitive content", "unknown_field", _GENERATION_ID,
                _PAID_API_KEY, _REQUEST_ID, str(prior["id"]), str(org_id), str(auth_user_id), workspace_id,
            ))
            with pytest.raises(FileExistsError):
                await recover_with_checkpoint(app, prior["id"], bearer("aal2"), tmp_path)
            if scenario in _INVALID_HISTORY:
                assert recovered.status_code == 409
                assert (await _ledger(pg_pool, org_id))[0]["lease_epoch"] == previous_epoch
            else:
                assert (await _ledger(pg_pool, org_id))[0]["lease_epoch"] == previous_epoch + 1
                if scenario not in _SUCCESS:
                    # A failed lookup or audit consumes the entire authorization.
                    await pg_pool.execute(
                        """UPDATE provider_attempt_runtime SET lease_expires_at=now()-interval '1 second'
                           WHERE organization_id=$1 AND attempt_id=$2""", org_id, prior["id"],
                    )
                    assert (await client.post(recovery_url, headers=bearer("aal2"))).status_code == 409
                    assert (await _ledger(pg_pool, org_id))[0]["lease_epoch"] == previous_epoch + 1
            assert recovery_requests == [_GENERATION_ID] * (1 if scenario in _INVALID_HISTORY else 2)
            trace = permit.lookup_diagnostics
            assert "private@example.test" not in json.dumps(trace)
            assert "sensitive content" not in json.dumps(trace)
            if recovered is not None:
                assert "stage" not in recovered.json() and "reason" not in recovered.json()
            if scenario == "renew_cancel":
                assert trace["stage"] == "lookup" and trace["reason"] == "cancelled"
                assert trace["cancelled"] and trace["statuses"] == [200]
            elif scenario in _INVALID_HISTORY:
                assert trace["stage"] == "claim" and trace["reason"] == "renewal_history"
            elif scenario in _SUCCESS:
                assert trace["stage"] == "committed" and trace["transaction"] == "committed"
                assert trace["chat_cost_matches"] and "reason" not in trace
            elif scenario in {"renew_404", "renew_stream_404"}:
                assert trace["stage"] == "lookup" and trace["reason"] == "http_not_found"
            elif scenario in {"renew_chat_cost", "renew_next_chat", "renew_rollback"}:
                assert trace["receipt_verified"] and trace["stage"] == "finalize"
                if scenario == "renew_rollback":
                    assert trace["reason"] == "audit_exception" and trace["transaction"] == "unconfirmed"
                else:
                    assert trace["reason"] == "cost_observation_mismatch" and not trace["chat_cost_matches"]
            else:
                assert trace["stage"] == "verify" and trace["reason"] == trace["failures"][0]
                if scenario == "renew_next_rejected":
                    assert trace["reason"] == "upstream_inference_request_cost_nonzero"
                    assert trace["receipt_notes"] == ["upstream_inference_cost_nonzero"]
                if scenario == "renew_multi":
                    assert trace["tariff_matches"] and trace["chat_cost_matches"]
                    assert set(trace["failures"]) == {
                        "upstream_inference_cost_nonzero", "upstream_inference_request_cost_nonzero",
                        "billed_duration_ms_nonzero", "latency_invalid",
                    }
                    assert trace["fields"]["upstream_inference_cost"] == "positive"
                    assert trace["fields"]["latency"] == "string"
        after, quota_after, org_after = await _ledger(pg_pool, org_id)
        assert after["id"] == prior["id"] and after["generation_id"] == _GENERATION_ID
        evidence = json.loads(after["metadata"])
        assert quota_after == quota
        assert evidence[route_key] == prior_metadata[route_key]
        assert org_after["messages_used_this_period"] == 7
        if scenario in _SUCCESS:
            assert recovered.status_code == 200, recovered.text
            assert recovered.json() == {"state": "verified", "provider": "openrouter"}
            assert after["dispatch_state"] == "verified" and after["lease_epoch"] > prior["lease_epoch"]
            assert evidence["accounting_status"] == "recorded"
            assert evidence["reconciliation_source"] == "openrouter_generation_api"
            assert evidence["provider_name"] == provider_name and evidence["native_tokens_reasoning"] == 1
            assert Decimal(evidence["provider_cost_usd"]) == Decimal(str(reported_cost))
            assert evidence["estimated_cost_eur"] == (None if paid else 0)
            assert (evidence["prompt_tokens"], evidence["completion_tokens"], evidence["total_tokens"]) == (10, 4, 14)
            assert org_after["ai_accounting_blocked"] is False
            replay = await client.post(recovery_url, headers=bearer("aal2"))
            assert replay.status_code == 200 and replay.json()["state"] == "verified"
            if paid:
                assert evidence["endpoint_id"] == route["endpoint_id"]
                if renewal:
                    audit = json.loads(await pg_pool.fetchval(
                        """SELECT details FROM audit_log
                           WHERE organization_id=$1 AND target_id=$2 AND action='provider_attempt.reconciled'""",
                        org_id, prior["id"],
                    ))
                    for proof in (audit, evidence):
                        assert proof["receipt_policy"] == permit.receipt_policy
                        if scenario in _STREAMED:
                            assert trace["streamed_state"] == _STREAMED[scenario]
                            assert proof["receipt_notes"] == ["streamed_" + _STREAMED[scenario]]
                            assert proof["latency_ms"] == 27
                        if scenario == "renew_next":
                            assert proof["latency_ms"] is None
                            assert proof["receipt_notes"] == [
                                "upstream_inference_cost_nonzero", "upstream_inference_prompt_cost_mismatch",
                                "upstream_inference_completions_cost_mismatch", "streamed_null", "latency_unreported",
                            ]
                        if scenario in _NEXT:
                            assert proof["receipt_notes"] == runner_api["receipt_evidence"](evidence, "verified")["receipt_notes"]
                        assert proof["service_tier"] is None and proof["tier_source"] == "unreported"
                        assert sorted(proof["unreported_counters"]) == sorted(_NULL_AUX)
                    assert all(permit.lookup_diagnostics[key] is True for key in (
                        "generation_matches", "attempt_matches", "workspace_matches", "tariff_matches",
                        "receipt_verified",
                    ))
                    assert audit["lease_epoch"] == previous_epoch + 1
                    assert audit["generation_id"] == _GENERATION_ID
                    assert audit["endpoint_id"] == route["endpoint_id"]
                else:
                    assert evidence["service_tier"] == "default"
                    assert evidence["tier_source"] == ("chat" if scenario == "concurrent" else "generation")
                # Retry with a fresh application request after release of the
                # hold. The original paid dispatch still consumes the slot.
                new_generation = await submit_message()
                assert new_generation.status_code == 502, new_generation.text
        else:
            if scenario != "renew_cancel":
                assert recovered.status_code in {403, 409, 503}, recovered.text
            assert after["dispatch_state"] == "uncertain" and evidence["accounting_status"] == "unresolved"
            if scenario in {"over_budget", "zero_cost", "renew_chat_cost", "renew_next_chat"}:
                assert Decimal(evidence["provider_cost_usd"]) == Decimal(str(recovered_cost))
                assert evidence["provider_cost_conflict"] is True
            else:
                assert evidence.get("provider_cost_usd") is None
            assert org_after["ai_accounting_blocked"] is True

    assert len(generation_requests) == 1
    expected_gets = 0 if scenario in {"missing_permit", "changed_key"} else 1
    if renewal and scenario not in _INVALID_HISTORY:
        expected_gets += 1
    assert recovery_requests == [_GENERATION_ID] * expected_gets
    assert unexpected_requests == []
    assert await pg_pool.fetchval(
        """SELECT count(*) FROM usage_events
            WHERE organization_id=$1 AND event_type='system.provider_attempt'""", org_id,
    ) == 1
    assert await pg_pool.fetchval(
        """SELECT count(*) FROM audit_log
            WHERE organization_id=$1 AND target_id=$2 AND action='provider_attempt.reconciled'""",
        org_id, prior["id"],
    ) == (1 if scenario in _SUCCESS else 0)

    if scenario == "bounded":
        from src.core.provider_budget import reserve_dispatch, SpendDenied
        # A second *economic check* fits only once the real application
        # transaction replaced the hold by exactly the simulated charge.
        assert await pg_pool.fetchval(
            """SELECT details->>'budget_hold_usd' FROM provider_attempt_evidence
                WHERE organization_id=$1 AND attempt_id=$2 AND event_type='dispatch_authorized'""",
            org_id, prior["id"],
        ) == "0.01"
        async with pg_pool.acquire() as conn, conn.transaction():
            await reserve_dispatch(conn, org_id, uuid.uuid4(), route)
            monkeypatch.setenv("MELPIS_AI_GLOBAL_USD", "0.0100045")
            with pytest.raises(SpendDenied):
                await reserve_dispatch(conn, org_id, uuid.uuid4(), route)
