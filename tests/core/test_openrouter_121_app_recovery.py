"""Offline rehearsal of the authentic #121 B3–B4 protocol.

Run against the repository's disposable PostgreSQL fixture. Real router,
CrewAI, authorization, A04/A03 and recovery run with an offline provider.
"""

import asyncio
import json
import time
import uuid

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
_GENERATION_ID = "gen-fixture-121"
_REQUEST_ID = "req-fixture-121"


def _wire_response(payload, *, headers=None):
    return httpx.Response(
        200, stream=httpx.ByteStream(json.dumps(payload).encode()), headers=headers,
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
            WHERE u.organization_id=$1 AND u.event_type='system.quota_reservation'""",
        organization_id,
    )
    organization = await pool.fetchrow(
        """SELECT ai_accounting_blocked, messages_used_this_period
             FROM organizations WHERE id=$1""",
        organization_id,
    )
    return attempt, quota, organization


@pytest.mark.asyncio
async def test_openrouter_recovery_through_authenticated_simulator(
    pg_pool, repo, sample_org, monkeypatch,
):
    from src.api.routes import simulator
    from src.core import provider_accounting
    from src.core.auth import dependencies
    from src.core.billing import routes as billing_routes
    from src.core.receptionist.conversation_orchestrator import ConversationOrchestrator

    org_id = sample_org["id"]
    auth_user_id = uuid.uuid4()
    await pg_pool.execute(
        "INSERT INTO auth.users(id,email) VALUES($1,$2)",
        auth_user_id, f"{auth_user_id}@example.test",
    )
    await pg_pool.execute(
        """INSERT INTO organization_memberships(organization_id,user_id,ruolo,joined_at)
           SELECT $1,id,'owner',now() FROM user_profiles WHERE auth_user_id=$2""",
        org_id, auth_user_id,
    )
    await pg_pool.execute(
        """UPDATE organizations SET subscription_status='trialing', subscription_id=NULL,
                  trial_start=now()-interval '1 hour', trial_end=now()+interval '6 days',
                  messages_limit=500, messages_used_this_period=7, business_profile=$2::jsonb
            WHERE id=$1""",
        org_id, json.dumps({"nome_attivita": "Pizzeria sintetica", "tipo_attivita": "ristorante",
                            "citta": "Roma", "orari_apertura": "18:00–22:00"}),
    )
    config = {
        "SUPABASE_URL": "https://auth.example.test",
        "SUPABASE_JWT_AUD": "authenticated",
        "RATE_LIMIT_BACKEND": "memory",
        "DEMO_MODE": "false",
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

    def bearer(aal):
        now = int(time.time())
        payload = {
            "sub": str(auth_user_id), "aud": "authenticated",
            "iss": f"{config['SUPABASE_URL']}/auth/v1", "iat": now,
            "exp": now + 600, "aal": aal,
            "amr": [{"method": "totp", "timestamp": now}] if aal == "aal2" else [],
        }
        token = jwt.encode(payload, private_key, algorithm="ES256", headers={"kid": jwk["kid"]})
        return {"Authorization": f"Bearer {token}"}

    monkeypatch.setattr(dependencies, "_get_supabase_jwks", jwks)
    monkeypatch.setattr(provider_accounting, "_PROVIDER_LEASE_SECONDS", 3)

    prices = {"prompt": "0", "completion": "0", "request": "0"}
    endpoint = {
        "model_id": _MODEL, "tag": _PIN, "provider_name": _PROVIDER, "status": 0,
        "pricing": prices, "supported_parameters": [
            "temperature", "max_tokens", "stop", "response_format",
        ],
    }
    model = {
        "id": _MODEL, "canonical_slug": _MODEL, "pricing": prices,
        "endpoints": ["/api/v1/chat/completions"],
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
    }
    generation_requests = []
    recovery_requests = []
    unexpected_requests = []
    generation_created_at = None

    def provider(request):
        if request.url.host != "openrouter.ai" or request.headers.get("authorization") != f"Bearer {_API_KEY}":
            unexpected_requests.append((request.method, request.url.host))
            raise AssertionError("Unexpected external request in offline rehearsal")
        path = request.url.path
        if request.method == "GET":
            if path == "/api/v1/models/user":
                return _wire_response({"data": [model]})
            if path == f"/api/v1/models/{_MODEL}/endpoints":
                return _wire_response({"data": {"id": _MODEL, "endpoints": [endpoint]}})
            if path == "/api/v1/endpoints/zdr":
                return _wire_response({"data": [{**endpoint, "safety_retention": False}]})
            if path == "/api/v1/generation":
                recovery_requests.append(request.url.params.get("id"))
                assert recovery_requests == [_GENERATION_ID]
                return _wire_response({"data": {
                    "id": _GENERATION_ID, "request_id": _REQUEST_ID,
                    "external_user": generation_requests[0]["user"], "model": _MODEL,
                    "provider_name": _PROVIDER, "data_region": "global", "is_byok": False,
                    "created_at": generation_created_at, "latency": 27, "finish_reason": "stop",
                    "native_tokens_prompt": 10, "native_tokens_completion": 4,
                    "native_tokens_reasoning": 1, "total_cost": 0,
                }})
        if request.method == "POST" and path == "/api/v1/chat/completions":
            assert request.headers.get("x-openrouter-metadata") == "enabled"
            generation_requests.append(json.loads(request.content))
            assert len(generation_requests) == 1
            return _wire_response({
                "id": _GENERATION_ID, "request_id": _REQUEST_ID, "model": _MODEL,
                "provider": _PROVIDER, "choices": [{"message": {
                    "content": "La risposta sintetica non deve essere riprodotta.",
                }}], "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                                "total_tokens": 14, "cost": 0, "is_byok": False},
            }, headers={"x-generation-id": _GENERATION_ID, "x-request-id": _REQUEST_ID})
        unexpected_requests.append((request.method, path))
        raise AssertionError("Unexpected route in offline rehearsal")

    # Restrict both possible CrewAI transport paths, keeping their actual client
    # validation, payload construction and accounting in place.
    def sync_transport(_transport, request):
        return provider(request)

    async def async_transport(_transport, request):
        await request.aread()
        return provider(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync_transport)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_transport)

    saved_identity = provider_accounting.ProviderAccountingContext.record_provider_ids
    interruptions = []

    async def interrupt_after_durable_identity(context, attempt, **ids):
        result = await saved_identity(context, attempt, **ids)
        if ids.get("generation_id") == _GENERATION_ID:
            interruptions.append(attempt.attempt_id)
            raise RuntimeError("offline rehearsal interruption after durable generation identity")
        return result

    monkeypatch.setattr(provider_accounting.ProviderAccountingContext, "record_provider_ids",
                        interrupt_after_durable_identity)
    app = FastAPI()
    app.include_router(simulator.router)
    app.include_router(billing_routes.router)
    app.state.repo = repo
    app.state.orchestrator = ConversationOrchestrator(billing_repo=repo.billing_repo)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        initial = await client.post("/api/messaggio", headers={
            **bearer("aal1"), "Idempotency-Key": str(uuid.uuid4()),
        }, json={"testo": "Quali sono i vostri orari?", "id_conversazione": str(uuid.uuid4())})
        assert initial.status_code == 502, initial.text
        assert interruptions and len(interruptions) == 1
        sent, = generation_requests
        assert sent["model"] == _MODEL
        assert sent["user"] == str(interruptions[0])
        assert "models" not in sent
        preferences = sent["provider"]
        assert preferences["only"] == [_PIN]
        assert preferences["allow_fallbacks"] is False
        assert preferences["data_collection"] == "deny"
        assert preferences["zdr"] is True
        assert preferences["require_parameters"] is True
        assert preferences["max_price"] == {"prompt": 0, "completion": 0, "request": 0, "image": 0}
        assert recovery_requests == []
        prior, quota, org = await _ledger(pg_pool, org_id)
        assert prior["id"] == interruptions[0] and prior["generation_id"] == _GENERATION_ID
        assert prior["dispatch_state"] == "uncertain"
        prior_metadata = json.loads(prior["metadata"])
        assert prior_metadata["accounting_status"] == "unresolved"
        assert prior_metadata["openrouter_free_route"]["upstream"] == _PIN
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
        denied = await client.post(recovery_url, headers=bearer("aal1"))
        assert denied.status_code == 403
        assert recovery_requests == []
        recovered = await client.post(recovery_url, headers=bearer("aal2"))
        assert recovered.status_code == 200, recovered.text
        assert recovered.json() == {"state": "verified", "provider": "openrouter"}
        after, quota_after, org_after = await _ledger(pg_pool, org_id)
        assert after["id"] == prior["id"] and after["generation_id"] == _GENERATION_ID
        assert after["dispatch_state"] == "verified" and after["lease_epoch"] > prior["lease_epoch"]
        evidence = json.loads(after["metadata"])
        assert evidence["accounting_status"] == "recorded"
        assert evidence["reconciliation_source"] == "openrouter_generation_api"
        assert evidence["provider_name"] == _PROVIDER and evidence["native_tokens_reasoning"] == 1
        assert evidence["openrouter_free_route"] == prior_metadata["openrouter_free_route"]
        assert evidence["provider_cost_usd"] == "0" and evidence["estimated_cost_eur"] == 0
        assert (evidence["prompt_tokens"], evidence["completion_tokens"], evidence["total_tokens"]) == (10, 4, 14)
        assert quota_after == quota
        assert dict(org_after) == {"ai_accounting_blocked": False, "messages_used_this_period": 7}

        replay = await client.post(recovery_url, headers=bearer("aal2"))
        assert replay.status_code == 200 and replay.json()["state"] == "verified"

    assert len(generation_requests) == 1 and recovery_requests == [_GENERATION_ID]
    assert unexpected_requests == []
    assert await pg_pool.fetchval(
        """SELECT count(*) FROM usage_events
            WHERE organization_id=$1 AND event_type='system.provider_attempt'""", org_id,
    ) == 1
    assert await pg_pool.fetchval(
        """SELECT count(*) FROM audit_log
            WHERE organization_id=$1 AND target_id=$2 AND action='provider_attempt.reconciled'""",
        org_id, prior["id"],
    ) == 1
