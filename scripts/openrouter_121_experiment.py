"""Operator-only #121 rehearsal. Run as a module from the reviewed checkout."""

import argparse
import asyncio
import contextlib
from getpass import GetPassWarning, getpass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from uuid import UUID, uuid4
import warnings


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "pgvector/pgvector:0.7.4-pg16"
PROFILE = {
    "nome": "Centro estetico sintetico",
    "tipo_attivita": "centro_estetico",
    "verticale": "centro_estetico",
    "orari": "09:00-18:00",
}
QUESTION = "Quali sono i vostri orari?"
PROTOCOL = "receipt-v2"
CHALLENGE = f"AUTORIZZO UNA POST MELPIS 121 {PROTOCOL}"
INITIAL_QUOTA = 7


class ExperimentError(Exception):
    """Sanitized operator-facing failure."""


def docker(arguments, *, timeout=20, password=None):
    # Never use a Docker context or daemon named by credentials/environment
    # overrides. Verify the selected context is local before making changes.
    env = os.environ.copy()
    for key in tuple(env):
        if key.upper().startswith("DOCKER_") or key.upper() == "POSTGRES_PASSWORD":
            env.pop(key)
    if password is not None:
        env["POSTGRES_PASSWORD"] = password
    try:
        result = subprocess.run(
            ["docker", *arguments], capture_output=True, text=True, timeout=timeout, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ExperimentError("Docker locale non disponibile") from None
    if result.returncode:
        raise ExperimentError("Operazione Docker locale non riuscita")
    return result.stdout.strip()


def local_docker_context():
    context = docker(["context", "show"])
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", context):
        raise ExperimentError("Contesto Docker non valido")
    host = docker(["context", "inspect", context, "--format", '{{(index .Endpoints "docker").Host}}'])
    if host not in {
        "npipe:////./pipe/docker_engine", "npipe:////./pipe/dockerDesktopLinuxEngine",
        "unix:///var/run/docker.sock", f"unix://{Path.home()}/.docker/desktop/docker.sock",
    }:
        raise ExperimentError("Il collaudo richiede un daemon Docker locale")
    if host.startswith("unix://") and not Path(host.removeprefix("unix://")).is_socket():
        raise ExperimentError("Socket Docker locale non disponibile")
    return ["--context", context]


def state_directory():
    local_state = Path.home() / ("AppData/Local" if os.name == "nt" else ".local/state")
    directory = local_state / "Melpis" / "openrouter-121-experiment"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.resolve().is_relative_to(ROOT):
        raise ExperimentError("Lo stato operativo deve restare fuori dal checkout")
    return directory


def successor_slot(directory, workspace):
    """One fixed successor in the original workspace. Never rotate or reset claims."""
    previous = directory / f"{workspace}.claim"
    path = directory / f"{workspace}.{PROTOCOL}.claim"
    if path.exists() or path.is_symlink():
        raise ExperimentError("Prova receipt-v2 già riservata su questa macchina")
    try:
        if previous.is_symlink() or not previous.is_file() or previous.stat().st_size > 512:
            raise ValueError
        claim = json.loads(previous.read_text(encoding="utf-8"))
        predecessor = UUID(claim["run_id"])
        if not predecessor.int or claim != {"workspace_id": str(workspace), "run_id": str(predecessor)}:
            raise ValueError
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        raise ExperimentError("Claim precedente del workspace assente o non valido") from None
    return path, predecessor


def claim_workspace(directory, workspace, run_id):
    path, predecessor = successor_slot(directory, workspace)
    if run_id == predecessor:
        raise ExperimentError("La nuova prova richiede un identificativo distinto")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ExperimentError("Questo workspace ha già una prova riservata su questa macchina") from None
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump({"workspace_id": str(workspace), "run_id": str(run_id),
                   "protocol": PROTOCOL, "predecessor": str(predecessor)}, file)
        file.flush()
        os.fsync(file.fileno())


@contextlib.contextmanager
def local_jwks(jwk):
    body = json.dumps({"keys": [jwk]}).encode()

    class JwksHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/auth/v1/.well-known/jwks.json":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), JwksHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def isolate_environment(issuer, directory):
    # Never load the checkout's .env or retain credentials/configuration meant
    # for real customer accounts. Only the dedicated key enters the permit.
    for key in tuple(os.environ):
        if key.upper().startswith((
            "SUPABASE_", "OPENROUTER_", "GROQ_", "STRIPE_", "META_", "WHATSAPP_",
            "GOOGLE_", "REDIS_", "DATABASE_", "OTEL_", "SENTRY_", "AWS_",
            "CREWAI_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "PG", "DOCKER_",
            "AI_", "LLM_", "OPENAI_", "GEMINI_", "ANTHROPIC_", "OPENLIT_", "LANGFUSE_",
        )):
            os.environ.pop(key)
    os.environ.update({
        "PYTHON_DOTENV_DISABLED": "1",
        "SUPABASE_URL": issuer,
        "SUPABASE_JWT_AUD": "authenticated",
        "APP_ENV": "test",
        "SANDBOX_ONLY": "true",
        "DEMO_MODE": "false",
        "LLM_COST_POLICY": "free_only",
        "RATE_LIMIT_BACKEND": "memory",
        "NO_PROXY": "127.0.0.1",
        "no_proxy": "127.0.0.1",
        "OTEL_SDK_DISABLED": "true",
        "CREWAI_DISABLE_TELEMETRY": "true",
        "CREWAI_STORAGE_DIR": str(directory / "crewai"),
    })


async def provision(conn, organization, owner):
    # This database is created here in a fresh container. None of these
    # statements are applied to a DSN supplied by the operator.
    await conn.execute("""
        CREATE ROLE anon NOLOGIN;
        CREATE ROLE authenticated NOLOGIN;
        CREATE ROLE service_role NOLOGIN;
        CREATE SCHEMA auth;
        CREATE TABLE auth.users (id uuid PRIMARY KEY, email text);
        CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE
            AS $$ SELECT NULL::uuid $$;
        CREATE FUNCTION auth.jwt() RETURNS jsonb LANGUAGE sql STABLE
            AS $$ SELECT '{}'::jsonb $$;
        GRANT USAGE ON SCHEMA public TO service_role;
    """)
    schema = ROOT / "src/core/db"
    sql_paths = [
        ROOT / "src/whatsapp/schema.sql", schema / "schema.sql", schema / "triggers.sql",
        *sorted((schema / "migrations").glob("[0-9][0-9][0-9]_*.sql")),
    ]
    for path in sql_paths:
        await conn.execute(path.read_text(encoding="utf-8"))
    await conn.execute("""
        INSERT INTO organizations (
            id, name, subscription_status, trial_start, trial_end,
            messages_limit, messages_used_this_period, business_profile
        ) VALUES ($1,'Centro estetico sintetico','trialing',
            now()-interval '1 hour',now()+interval '6 days',500,$2,$3::jsonb)
    """, organization, INITIAL_QUOTA, json.dumps(PROFILE))
    await conn.execute(
        "INSERT INTO auth.users(id,email) VALUES($1,'owner-121@example.test')", owner,
    )
    await conn.execute("""
        INSERT INTO organization_memberships(organization_id,user_id,ruolo,joined_at)
        SELECT $1,id,'owner',now() FROM user_profiles WHERE auth_user_id=$2
    """, organization, owner)


async def attempt_state(pool, organization):
    rows = await pool.fetch("""
        SELECT u.id, u.metadata, r.generation_id, r.dispatch_state, r.lease_epoch,
               greatest(extract(epoch FROM r.lease_expires_at - now()),0) AS lease_seconds
        FROM usage_events u JOIN provider_attempt_runtime r
            ON r.organization_id=u.organization_id AND r.attempt_id=u.id
        WHERE u.organization_id=$1 AND u.event_type='system.provider_attempt'
    """, organization)
    if len(rows) > 1:
        raise ExperimentError("Il ledger contiene più di un tentativo")
    return rows[0] if rows else None


def receipt_evidence(metadata, dispatch_state):
    from src.core.openrouter_paid_test import BEDROCK_ENDPOINT_ID, UPSTREAM
    from src.core.provider_evidence import ProviderHttpDiagnostic

    evidence = {"controlled_fault": metadata.get("controlled_fault") is True}
    if "provider_http_error" in metadata:
        evidence["provider_http_error"] = ProviderHttpDiagnostic(**metadata["provider_http_error"]).as_metadata()
    if dispatch_state != "verified":
        return evidence
    route = metadata["openrouter_paid_test_route"]
    reported = (metadata.get("tier_source") in ("chat", "generation")
                and metadata.get("service_tier") == "default")
    if "receipt_policy" in metadata:
        from src.core.provider_recovery import RECEIPT_NOTES, TEXT_NULLABLE_COUNTERS

        counters = metadata.get("unreported_counters")
        if metadata["receipt_policy"] == "text-cost-v2":
            notes = metadata.get("receipt_notes")
            if (type(notes) is not list or notes != [name for name in RECEIPT_NOTES if name in notes]
                    or ("latency_unreported" in notes) != (metadata.get("latency_ms") is None)):
                raise ExperimentError("Note della ricevuta incoerenti")
            evidence.update(receipt_notes=notes, latency_ms=metadata["latency_ms"])
        if (metadata["receipt_policy"] not in ("text-cost-v1", "text-cost-v2") or type(counters) is not list
                or counters != [name for name in TEXT_NULLABLE_COUNTERS if name in counters]):
            raise ExperimentError("Prova tariffaria incoerente")
        evidence.update(receipt_policy=metadata["receipt_policy"], unreported_counters=counters)
        reported = reported or (metadata.get("tier_source") == "unreported"
                                and "service_tier" in metadata and metadata["service_tier"] is None
                                and metadata.get("chat_service_tier") is None)
    if (not evidence["controlled_fault"] or "provider_http_error" in evidence
            or metadata.get("accounting_status") != "recorded"
            or metadata.get("reconciliation_source") != "openrouter_generation_api"
            or route.get("experimental") is not True or route.get("upstream") != UPSTREAM
            or route.get("endpoint_id") != BEDROCK_ENDPOINT_ID
            or metadata.get("endpoint_id") != BEDROCK_ENDPOINT_ID
            or not reported):
        raise ExperimentError("Ricevuta autenticata incompleta o incoerente")
    evidence.update(tier_source=metadata["tier_source"], authenticated_endpoint_id=metadata["endpoint_id"],
                    authenticated_service_tier=metadata["service_tier"], mapped_upstream=UPSTREAM)
    return evidence


async def final_evidence(pool, organization, attempt):
    org = await pool.fetchrow("""
        SELECT ai_accounting_blocked, messages_used_this_period
          FROM organizations WHERE id=$1
    """, organization)
    audits = await pool.fetchval("""
        SELECT count(*) FROM audit_log
        WHERE organization_id=$1 AND target_id=$2 AND action='provider_attempt.reconciled'
    """, organization, attempt["id"])
    metadata = json.loads(attempt["metadata"])
    route = metadata["openrouter_paid_test_route"]
    quota = await pool.fetchrow("""
        SELECT u.metadata->>'state' AS reservation, s.status AS response_state,
               s.response IS NULL AS response_absent
        FROM usage_events u JOIN simulation_requests s
            ON s.organization_id=u.organization_id AND s.request_id=u.id
        WHERE u.organization_id=$1 AND u.id::text=$2 AND u.event_type='system.quota_reservation'
    """, organization, metadata["context"]["quota_operation_id"])
    return {
        "hold": org["ai_accounting_blocked"],
        "quota_unchanged": org["messages_used_this_period"] == INITIAL_QUOTA,
        "quota_reservation": dict(quota) if quota is not None else None,
        "audit_count": audits,
        "attempt_id": str(attempt["id"]),
        "generation_id": attempt["generation_id"],
        "dispatch_state": attempt["dispatch_state"],
        "lease_epoch": attempt["lease_epoch"],
        "reserved_cost_usd": route["reserved_cost_usd"],
        **receipt_evidence(metadata, attempt["dispatch_state"]),
        **{key: metadata[key] for key in (
            "accounting_status", "reconciliation_source", "actual_model", "provider_name",
            "provider_request_id", "provider_cost_usd", "provider_cost_conflict", "prompt_tokens",
            "completion_tokens", "total_tokens", "native_tokens_reasoning",
        ) if key in metadata},
    }


async def recover_with_checkpoint(app, attempt_id, headers, directory):
    """Call only the in-process recovery endpoint. Preserve diagnostics before DB readback."""
    import httpx

    permit = app.state.openrouter_paid_test
    permit.assert_test_process()
    target = directory / "recovery-diagnostic.json"
    # Exclusive creation before any lookup. Never reopen an existing run after interruption.
    with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
        reply = None
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
            ) as client:
                path = f"/api/billing/provider-attempts/{UUID(str(attempt_id))}/recover"
                reply = await client.post(path, headers=headers)
            return reply
        finally:
            # Server-only trace populated by a fixed vocabulary. No request, response or identifiers.
            json.dump({"version": 1, "http": reply.status_code if reply is not None else None,
                       "lookup": permit.lookup_diagnostics, "readback": "pending"}, file, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())


async def experiment(context, provider_organization, workspace, run_id, key, report, *, private_key, kid):
    import asyncpg
    import httpx
    import jwt
    from fastapi import FastAPI

    from src.api.routes import simulator
    from src.core.auth.dependencies import close_http_client
    from src.core.billing import routes as billing_routes
    from src.core.db.repository import CoreRepository
    from src.core.openrouter_paid_test import OpenRouterPaidTest
    from src.core.receptionist.conversation_orchestrator import ConversationOrchestrator

    organization, owner = uuid4(), uuid4()
    password = secrets.token_hex(24)
    name = f"melpis-121-{run_id.hex}"
    docker([*context, "image", "inspect", IMAGE])
    docker([
        *context, "run", "--detach", "--pull=never", "--name", name,
        "--label", f"melpis.openrouter121.run={run_id}",
        "--publish", "127.0.0.1::5432", "--env", "POSTGRES_PASSWORD",
        "--env", "POSTGRES_DB=melpis_121", IMAGE,
    ], password=password, timeout=60)
    report["postgres_container"] = name
    try:
        binding = docker([*context, "port", name, "5432/tcp"])
        match = re.fullmatch(r"127\.0\.0\.1:(\d{1,5})", binding)
        if not match:
            raise ExperimentError("Binding PostgreSQL non isolato")
        for _ in range(30):
            try:
                # TCP skips the temporary Unix-socket-only initdb server.
                docker([*context, "exec", name, "pg_isready", "-h", "127.0.0.1", "-d", "melpis_121"])
                break
            except ExperimentError:
                await asyncio.sleep(1)
        else:
            raise ExperimentError("PostgreSQL sintetico non pronto")
        async with asyncpg.create_pool(
            host="127.0.0.1", port=int(match.group(1)), user="postgres",
            password=password, database="melpis_121", min_size=1, max_size=5,
            server_settings={"search_path": "public, extensions"},
        ) as pool:
            async with pool.acquire() as conn:
                await provision(conn, organization, owner)
            repo = CoreRepository(pool=pool)
            scope = OpenRouterPaidTest(
                organization_id=organization, owner_auth_user_id=owner, run_id=run_id,
                workspace_id=str(workspace), api_key=key, experimental=True,
                provider_organization_id=provider_organization,
            )
            report["lookup"] = scope.lookup_diagnostics
            app = FastAPI()
            app.include_router(simulator.router)
            app.include_router(billing_routes.router)
            app.state.repo = repo
            app.state.openrouter_paid_test = scope
            app.state.orchestrator = ConversationOrchestrator(billing_repo=repo.billing_repo, paid_test=scope)

            def bearer():
                now = int(time.time())
                token = jwt.encode({
                    "sub": str(owner), "aud": "authenticated", "iss": f"{os.environ['SUPABASE_URL']}/auth/v1",
                    "iat": now, "exp": now + 600, "aal": "aal2",
                    "amr": [{"method": "totp", "timestamp": now}],
                }, private_key, algorithm="ES256", headers={"kid": kid})
                return {"Authorization": f"Bearer {token}"}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                response = await client.post("/api/messaggio", headers={
                    **bearer(), "Idempotency-Key": str(uuid4()),
                }, json={"testo": QUESTION, "id_conversazione": str(uuid4())})
                report["simulator_status"] = response.status_code
                before = await attempt_state(pool, organization)
                if before is None:
                    raise ExperimentError("Nessun tentativo nel ledger sintetico")
                before_evidence = await final_evidence(pool, organization, before)
                report["before_recovery"] = before_evidence
                report["evidence"] = before_evidence
                if (response.status_code != 502 or not before["generation_id"] or not before_evidence["hold"]
                        or not before_evidence["controlled_fault"] or "provider_http_error" in before_evidence
                        or before_evidence.get("accounting_status") != "unresolved"
                        or before_evidence["audit_count"] != 0 or not before_evidence["quota_unchanged"]
                        or before["dispatch_state"] != "uncertain"):
                    raise ExperimentError("Generation ID recuperabile o interruzione controllata assenti")
                wait = float(before["lease_seconds"])
                if not 0 <= wait <= 120:
                    raise ExperimentError("Scadenza lease inattesa")
                await asyncio.sleep(wait + 0.1)
                recovery = f"/api/billing/provider-attempts/{before['id']}/recover"
                first = await recover_with_checkpoint(
                    app, before["id"], bearer(), state_directory() / run_id.hex,
                )
                report["recovery_status"] = first.status_code
                after = await attempt_state(pool, organization)
                evidence = await final_evidence(pool, organization, after)
                report["evidence"] = evidence
                if first.status_code != 200 or first.json().get("state") != "verified":
                    raise ExperimentError("Recovery autentico incompleto. Verificare hold e ledger")
                if (evidence["hold"] or not evidence["quota_unchanged"] or evidence["audit_count"] != 1
                        or evidence["quota_reservation"] is None
                        or evidence["quota_reservation"] != before_evidence["quota_reservation"]
                        or after["generation_id"] != before["generation_id"]
                        or after["dispatch_state"] != "verified" or after["lease_epoch"] <= before["lease_epoch"]):
                    raise ExperimentError("Evidenze di finalizzazione incoerenti")
                statuses = list(scope.lookup_diagnostics.get("statuses", []))
                if not 1 <= len(statuses) <= 4 or statuses != [404] * (len(statuses) - 1) + [200]:
                    raise ExperimentError("Sequenza di lookup non verificata")
                replay = await client.post(recovery, headers=bearer())
                final = await final_evidence(pool, organization, await attempt_state(pool, organization))
                report["idempotent"] = (
                    replay.status_code == 200 and replay.json().get("state") == "verified" and final == evidence
                    and statuses == scope.lookup_diagnostics.get("statuses")
                )
                if not report["idempotent"]:
                    raise ExperimentError("Ripetizione del recovery non idempotente")
                report["outcome"] = "verified"
    finally:
        try:
            await close_http_client()
        finally:
            # Preserve the ledger/hold in a stopped, run-owned container.
            docker([*context, "stop", "--timeout", "6", name])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Richiede conferma interattiva prima dell'esecuzione")
    parser.add_argument("--organization", help="Identificativo verificato dell'organizzazione OpenRouter melpis")
    parser.add_argument("--workspace", type=UUID, help="UUID del workspace Test verificato dall'operatore")
    args = parser.parse_args()
    if not args.execute:
        print("Modalità informativa. Nessuna chiamata. Usare --execute, --organization e --workspace dopo il GO.")
        return 0
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,127}", args.organization or "")
            or args.workspace is None or not args.workspace.int or not sys.stdin.isatty()):
        parser.error("--execute richiede identificativo di melpis, UUID di test e un terminale interattivo")
    if any(os.getenv(name, "").strip().lower() not in {"", "test"} for name in ("APP_ENV", "ENVIRONMENT")):
        parser.error("Avviare da un processo locale pulito, senza configurazione applicativa")
    state = state_directory()
    successor_slot(state, args.workspace)
    if input(f"Digita {CHALLENGE} soltanto dopo il nuovo GO del fondatore: ") != CHALLENGE:
        return 1
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        key = getpass("Chiave melpis-121-recovery-test da «OpenRouter - Test #121» in 1Password: ")
    if not re.fullmatch(r"[!-~]{16,256}", key):
        raise ExperimentError("Chiave Test assente o malformata")

    context = local_docker_context()
    docker([*context, "image", "inspect", IMAGE])
    run_id = uuid4()
    directory = state / run_id.hex
    directory.mkdir(mode=0o700)

    from cryptography.hazmat.primitives.asymmetric import ec
    from jwt.algorithms import ECAlgorithm

    private_key = ec.generate_private_key(ec.SECP256R1())
    kid = run_id.hex
    jwk = {**json.loads(ECAlgorithm.to_jwk(private_key.public_key())), "kid": kid, "alg": "ES256", "use": "sig"}
    report = {
        "protocol": PROTOCOL, "run_id": str(run_id), "workspace_id": str(args.workspace),
        "provider_organization_id": str(args.organization), "outcome": "pending",
    }
    claim_workspace(state, args.workspace, run_id)
    try:
        with local_jwks(jwk) as issuer:
            isolate_environment(issuer, directory)
            logging.disable(logging.CRITICAL)
            asyncio.run(experiment(
                context, args.organization, args.workspace, run_id, key, report, private_key=private_key, kid=kid,
            ))
    except ExperimentError as exc:
        report["error"] = str(exc)
    except (Exception, KeyboardInterrupt):
        report["error"] = "Interruzione locale. Esito da verificare sul ledger sintetico"
    finally:
        evidence = directory / "evidence.json"
        with evidence.open("x", encoding="utf-8") as file:
            json.dump(report, file, indent=2)
        print(f"Evidenza sanitizzata: {evidence}")
    return 0 if report["outcome"] == "verified" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ExperimentError, GetPassWarning, EOFError, KeyboardInterrupt) as exc:
        print(str(exc) if isinstance(exc, ExperimentError) else "Conferma o input protetto assenti", file=sys.stderr)
        raise SystemExit(1) from None
