"""Hardened ephemeral PostgreSQL/pgvector closure runner (Phase A Final Closure).

Guarantees strict isolation:
- Verifies local Docker Engine context (rejects DOCKER_HOST or non-local endpoints).
- Verifies exact pinned local image digest (`pgvector/pgvector:pg17`), uses `--pull=never`.
- Spins up a dedicated `--rm` container with `--tmpfs /var/lib/postgresql/data`,
  CPU/RAM limits (`--cpus=2 --memory=1g`), random loopback-only port (`127.0.0.1::5432`),
  and random DB, role, password, and `cluster_name`.
- Verifies container ID, `current_database()`, `current_user`, `cluster_name`, and
  completely empty `public` schema BEFORE any DDL.
- Uses an allowlisted child environment for pytest with NO inherited `DATABASE_URL`,
  `PG*`, `C24_PRIVATE_BOOKING_DATABASE_URL`, or external API keys/secrets.
- Never logs passwords or raw DSNs.
- Removes ONLY the container ID created by this execution in `finally` and verifies
  removal via `docker ps -a --filter id=<cid>`.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import secrets
import statistics
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg

PINNED_IMAGE = "sha256:ac08538c6f8b9904c33c8224c5e5706dbe760aca29db1d096972b4052c22a75d"
OUT_DIR = Path("eval/ai_reliability/phase_a_closure")

_ALLOWLIST_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
    "PYTHONPATH", "PYTHONHOME", "PYTHONUTF8", "PYTHONIOENCODING", "LANG", "LC_ALL",
    "MELPIS_EMBEDDING_MODEL_DIR", "MELPIS_EMBEDDING_CACHE_DIR",
})


def _docker(*args: str, timeout: int = 60) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=timeout).strip()


def _verify_local_docker() -> dict[str, str]:
    if os.getenv("DOCKER_HOST"):
        raise RuntimeError("DOCKER_HOST must be unset; remote Docker is forbidden")
    host = _docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not host.startswith(("npipe:////./pipe/", "unix:///var/run/docker.sock")):
        raise RuntimeError(f"Non-local Docker endpoint forbidden: {host}")
    server_ver = _docker("info", "--format", "{{.ServerVersion}}")
    img_id = _docker("image", "inspect", "pgvector/pgvector:pg17", "--format", "{{.Id}}")
    if img_id != PINNED_IMAGE:
        raise RuntimeError(f"Image digest mismatch: got {img_id}, expected {PINNED_IMAGE}")
    return {"docker_host": host, "server_version": server_ver, "image_id": img_id}


def _allowlisted_child_env(dsn: str, addr: str, port: str, name: str, password: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in _ALLOWLIST_ENV_KEYS
    }
    env.update({
        "TEST_DB_DSN": dsn,
        "PGHOST": addr,
        "PGPORT": str(port),
        "PGUSER": name,
        "PGPASSWORD": password,
        "PGDATABASE": name,
        "PGSSLMODE": "disable",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "DO_NOT_TRACK": "1",
        "ANONYMIZED_TELEMETRY": "False",
        "LLM_COST_POLICY": "free_only",
        "MELPIS_AI_SPEND_MODE": "off",
        "PYTHONPATH": str(Path.cwd()),
    })
    # Explicitly guarantee zero fallback to shared DBs or external providers
    for forbidden in (
        "DATABASE_URL", "POSTGRES_DSN", "SUPABASE_DB_URL", "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY", "C24_PRIVATE_BOOKING_DATABASE_URL",
        "OPENROUTER_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "STRIPE_SECRET_KEY",
        "META_APP_SECRET", "PGPASSFILE", "PGSERVICE",
    ):
        env.pop(forbidden, None)
    return env


def _peak_rss_mb() -> float:
    try:
        if os.name == "nt":
            class PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                ]
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            psapi = ctypes.windll.psapi
            psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PMC), ctypes.c_ulong]
            c = PMC()
            c.cb = ctypes.sizeof(PMC)
            psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb)
            return round(c.PeakWorkingSetSize / (1024**2), 2)
    except Exception:
        pass
    return 0.0


async def _apply_real_schema_and_migrations(conn: asyncpg.Connection) -> dict[str, Any]:
    """Apply exact production schema + triggers + numbered migrations on fresh isolated DB."""
    import glob

    await conn.execute("""
        CREATE SCHEMA IF NOT EXISTS auth;
        CREATE TABLE IF NOT EXISTS auth.users (id UUID PRIMARY KEY DEFAULT gen_random_uuid(), email TEXT);
        CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid AS $$ SELECT NULL::uuid $$ LANGUAGE sql STABLE;
        CREATE OR REPLACE FUNCTION auth.jwt() RETURNS jsonb AS $$ SELECT '{}'::jsonb $$ LANGUAGE sql STABLE;
        DO $$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon; END IF;
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated; END IF;
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role; END IF;
        END $$;
        GRANT USAGE ON SCHEMA public TO service_role;
    """)
    for base_sql in ("src/whatsapp/schema.sql", "src/core/db/schema.sql", "src/core/db/triggers.sql"):
        await conn.execute(Path(base_sql).read_text(encoding="utf-8"))
    applied = []
    for sql_path in sorted(glob.glob("src/core/db/migrations/[0-9][0-9][0-9]_*.sql")):
        await conn.execute(Path(sql_path).read_text(encoding="utf-8"))
        applied.append(Path(sql_path).name)
    pg_ver = await conn.fetchval("SELECT version()")
    vec_ver = await conn.fetchval("SELECT extversion FROM pg_extension WHERE extname='vector'")
    trgm_ver = await conn.fetchval("SELECT extversion FROM pg_extension WHERE extname='pg_trgm'")
    return {
        "postgres_version": pg_ver,
        "pgvector_version": vec_ver,
        "pg_trgm_version": trgm_ver,
        "migrations_applied_count": len(applied),
        "last_migration": applied[-1] if applied else None,
    }


async def _run_real_app_query_benchmark(dsn: str, addr: str, port: str, name: str, password: str) -> dict[str, Any]:
    """Section 5.2: EXPLAIN (ANALYZE, BUFFERS) on REAL DocumentRepository.search_similar schema.

    Compares exact filtered cosine, HNSW (default & iterative_scan), actual application
    regex `exact_codes` query, and FTS `to_tsvector('simple', content)` across a small
    tenant (100 chunks) and an unbalanced noisy tenant (4,000 chunks = SQL066 cap),
    using real offline MiniLM ONNX vectors, 100 queries x 3 repeats = 300 queries/mode.
    """
    from src.core.documenti.embedding_assets import OfflineOnnxEncoder

    pool = await asyncpg.create_pool(
        host=addr, port=int(port), database=name, user=name, password=password,
        ssl=False, min_size=2, max_size=4,
        server_settings={"search_path": "public, extensions"},
    )
    try:
        async with pool.acquire() as conn:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            meta = await _apply_real_schema_and_migrations(conn)
            await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

            org_small = uuid.UUID("11111111-1111-4111-8111-111111111111")
            org_med = uuid.UUID("22222222-2222-4222-8222-222222222222")
            org_large = uuid.UUID("33333333-3333-4333-8333-333333333333")
            for oid, oname in ((org_small, "Small SMB"), (org_med, "Med SMB"), (org_large, "Large Noisy SMB")):
                await conn.execute(
                    """INSERT INTO organizations (id, name, plan, subscription_status, business_profile)
                       VALUES ($1, $2, 'pro', 'active', '{"nome":"Bench","orari":"09:00-19:00"}'::jsonb)""",
                    oid, oname,
                )

            enc = OfflineOnnxEncoder()
            n_codes = 100
            # Include real edge-case codes (1-2, 1-20, 01-2, A0, AO, XB0000..XB0094)
            codes = ["1-2", "1-20", "01-2", "A0", "AO"] + [f"XB{i:04d}" for i in range(n_codes - 5)]
            small_texts = [f"{c} | Servizio Piccolo {c} | {25 + (i % 40)}.00 | EUR | durata 30 min" for i, c in enumerate(codes)]
            large_texts = [f"{c} | Servizio Grande {c} | {95 + (i % 40)}.00 | EUR | durata 45 min" for i, c in enumerate(codes)]
            queries = [f"Quanto costa il servizio {c}?" for c in codes]

            def _enc(xs: list[str], kind: str) -> list[str]:
                out = []
                for off in range(0, len(xs), 16):
                    for v in enc.encode(xs[off : off + 16], kind):
                        out.append("[" + ",".join(f"{float(x):.6f}" for x in v) + "]")
                return out

            v_small = _enc(small_texts, "passage")
            v_large = _enc(large_texts, "passage")
            q_vecs = _enc(queries, "query")

            # Insert active verified documents + inactive/unverified decoys on org_small
            doc_small = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-000000000001")
            doc_small_inactive = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-000000000002")
            doc_med = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-000000000001")
            doc_large = uuid.UUID("cccccccc-cccc-4ccc-8ccc-000000000001")

            for did, oid, dname, active, verified in (
                (doc_small, org_small, "listino_small.pdf", True, True),
                (doc_small_inactive, org_small, "listino_old.pdf", False, True),
                (doc_med, org_med, "listino_med.pdf", True, True),
                (doc_large, org_large, "listino_large.pdf", True, True),
            ):
                # Trigger 065/066 (`document_chunk_publication_guard`) resets index_verified=FALSE
                # if chunks are inserted while index_verified=TRUE. Insert unverified first, then publish!
                await conn.execute(
                    """INSERT INTO documents (id, organization_id, nome, tipo, stato, is_active, index_verified, revision, metadata)
                       VALUES ($1, $2, $3, 'upload', 'caricato', $4, FALSE, 1, '{"ocr_pages":0}'::jsonb)""",
                    did, oid, dname, active,
                )

            # Populate document_chunks: 100 small active + 50 small inactive + 400 med + 4000 large (deliberate cross-tenant identical codes!)
            chunk_rows = []
            for i in range(n_codes):
                chunk_rows.append((uuid.uuid4(), org_small, doc_small, i, small_texts[i], v_small[i], "{}"))
            for i in range(50):
                chunk_rows.append((uuid.uuid4(), org_small, doc_small_inactive, i, f"{codes[i]} | OLD | 999.00 | EUR", v_small[i], "{}"))
            for i in range(400):
                j = i % n_codes
                chunk_rows.append((uuid.uuid4(), org_med, doc_med, i, f"{codes[j]} | Med {i} | 77.00 | EUR", v_large[j], "{}"))
            for i in range(4000):
                j = i % n_codes
                # Note: use v_small[j] on half of large tenant to stress HNSW post-filter starvation!
                vec_use = v_small[j] if (i % 2 == 0) else v_large[j]
                chunk_rows.append((uuid.uuid4(), org_large, doc_large, i, large_texts[j], vec_use, "{}"))

            await conn.executemany(
                """INSERT INTO document_chunks (id, organization_id, document_id, chunk_index, content, embedding, metadata)
                   VALUES ($1, $2, $3, $4, $5, $6::vector, $7::jsonb)""",
                chunk_rows,
            )
            # Atomic publication step after all chunks are inserted (respects trigger 065/066)
            await conn.execute(
                """UPDATE documents SET index_verified = TRUE, stato = 'indicizzata'
                   WHERE id = ANY($1::uuid[])""",
                [doc_small, doc_small_inactive, doc_med, doc_large],
            )
            await conn.execute("ANALYZE documents; ANALYZE document_chunks;")

            # Inspect actual production indexes on document_chunks
            idx_rows = await conn.fetch(
                """SELECT indexname, indexdef, pg_relation_size(indexname::regclass) AS bytes
                   FROM pg_indexes WHERE schemaname='public' AND tablename='document_chunks' ORDER BY indexname"""
            )
            prod_indexes = [dict(r) for r in idx_rows]

            # Exact application SQL from DocumentRepository.search_similar (lines 144-171)
            sql_vec_app = """
                SELECT dc.id, dc.organization_id, dc.content, dc.metadata, dc.chunk_index,
                       COALESCE(d.metadata->>'ocr_pages','0') <> '0' AS contains_scan,
                       dc.document_id, d.nome as document_name, d.tipo, d.stato, d.is_active, d.revision,
                       dc.embedding <=> $2::vector AS distance
                FROM document_chunks dc
                JOIN documents d ON d.id = dc.document_id AND d.organization_id = $1
                WHERE dc.organization_id = $1
                  AND d.index_verified = TRUE AND d.stato = 'indicizzata' AND d.is_active = TRUE
                ORDER BY dc.embedding <=> $2::vector LIMIT $3
            """
            sql_regex_app = """
                SELECT dc.id, dc.organization_id, dc.content, dc.metadata, dc.chunk_index,
                       COALESCE(d.metadata->>'ocr_pages','0') <> '0' AS contains_scan,
                       dc.document_id, d.nome as document_name, d.tipo, d.stato, d.is_active, d.revision,
                       dc.embedding <=> $2::vector AS distance
                FROM document_chunks dc
                JOIN documents d ON d.id = dc.document_id AND d.organization_id = $1
                WHERE dc.organization_id = $1
                  AND d.index_verified = TRUE AND d.stato = 'indicizzata' AND d.is_active = TRUE
                  AND dc.content ~* $4
                ORDER BY dc.document_id, dc.chunk_index LIMIT $3
            """
            sql_fts_cmp = """
                SELECT dc.id, dc.organization_id, dc.content, dc.document_id, dc.chunk_index
                FROM document_chunks dc
                JOIN documents d ON d.id = dc.document_id AND d.organization_id = $1
                WHERE dc.organization_id = $1
                  AND d.index_verified = TRUE AND d.stato = 'indicizzata' AND d.is_active = TRUE
                  AND to_tsvector('simple', dc.content) @@ plainto_tsquery('simple', $2)
                ORDER BY dc.document_id, dc.chunk_index LIMIT $3
            """

            # Optional comparison GIN index (created ONLY in this ephemeral bench DB AFTER measuring production regex/HNSW!)
            bench_results: dict[str, Any] = {
                "schema_meta": meta,
                "row_counts": {"org_small_active": 100, "org_small_inactive": 50, "org_med": 400, "org_large": 4000},
                "production_indexes": prod_indexes,
                "table_bytes": await conn.fetchval("SELECT pg_relation_size('document_chunks'::regclass)"),
                "total_relation_bytes": await conn.fetchval("SELECT pg_total_relation_size('document_chunks'::regclass)"),
                "modes": {},
            }

            for t_label, oid, exp_prefix in (("small_100", org_small, "Servizio Piccolo"), ("large_4000", org_large, "Servizio Grande")):
                for mode_name in ("exact_cosine", "planner_default_vec", "hnsw_forced", "hnsw_iterative", "app_exact_code_regex"):
                    times_ms: list[float] = []
                    hit3_count = 0
                    fact_cov_count = 0
                    tenant_leaks = 0
                    plan_lines: list[str] = []
                    cpu0 = time.process_time()
                    async with conn.transaction():
                        if mode_name == "exact_cosine":
                            await conn.execute("SET LOCAL enable_indexscan = off; SET LOCAL enable_bitmapscan = off;")
                        elif mode_name in ("hnsw_forced", "hnsw_iterative"):
                            await conn.execute("SET LOCAL enable_seqscan = off; SET LOCAL enable_bitmapscan = off;")
                            if mode_name == "hnsw_iterative":
                                await conn.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order';")

                        for rep in range(3):
                            for qi in range(n_codes):
                                c = codes[qi]
                                qv = q_vecs[qi]
                                if mode_name == "app_exact_code_regex":
                                    pat = f"(^|[^[:alnum:]_-])({c})([^[:alnum:]_-]|$)"
                                    sql_use, params = sql_regex_app, (oid, qv, 9, pat)
                                else:
                                    sql_use, params = sql_vec_app, (oid, qv, 3)

                                if rep == 0 and qi == 0:
                                    ex = await conn.fetch("EXPLAIN (ANALYZE, BUFFERS) " + sql_use, *params)
                                    plan_lines = [r[0] for r in ex]
                                t0 = time.perf_counter()
                                rows = await conn.fetch(sql_use, *params)
                                times_ms.append((time.perf_counter() - t0) * 1000.0)

                                if any(r["organization_id"] != oid for r in rows):
                                    tenant_leaks += 1
                                expected_marker = f"{c} | {exp_prefix} {c} |"
                                if any(expected_marker in r["content"] for r in rows[:3]):
                                    hit3_count += 1
                                if any(expected_marker in r["content"] for r in rows):
                                    fact_cov_count += 1

                    cpu_s = round(time.process_time() - cpu0, 3)
                    bench_results["modes"][f"{t_label}__{mode_name}"] = {
                        "queries": len(times_ms),
                        "repeats": 3,
                        "p50_ms": round(statistics.median(times_ms), 3),
                        "p95_ms": round(statistics.quantiles(times_ms, n=100)[94], 3),
                        "cpu_seconds": cpu_s,
                        "peak_rss_mb": _peak_rss_mb(),
                        "hit_at_3": round(hit3_count / len(times_ms), 4),
                        "fact_coverage": round(fact_cov_count / len(times_ms), 4),
                        "tenant_leaks": tenant_leaks,
                        "uses_hnsw": any(("hnsw" in ln.lower() or "idx_chunks_org_embedding" in ln.lower()) for ln in plan_lines),
                        "explain_analyze_buffers": plan_lines,
                    }

            # Compare with ephemeral FTS GIN index (diagnostic comparison only — NOT a production migration!)
            # Also seed real local cross-tenant negative codes present ONLY in org_large / org_med
            # (never in org_small) to measure true cross-tenant isolation across both regex and FTS.
            foreign_only_codes = [f"FXONLY{i:03d}" for i in range(20)]
            foreign_texts = [f"{c} | Foreign Secret Service {c} | 888.00 | EUR" for c in foreign_only_codes]
            v_foreign = _enc(foreign_texts, "passage")
            q_foreign = _enc([f"Quanto costa {c}?" for c in foreign_only_codes], "query")
            doc_foreign = uuid.UUID("dddddddd-dddd-4ddd-8ddd-000000000001")
            await conn.execute(
                """INSERT INTO documents (id, organization_id, nome, tipo, stato, is_active, index_verified, revision, metadata)
                   VALUES ($1, $2, 'foreign_only_secrets.pdf', 'upload', 'caricato', TRUE, FALSE, 1, '{"ocr_pages":0}'::jsonb)""",
                doc_foreign, org_large,
            )
            await conn.executemany(
                """INSERT INTO document_chunks (id, organization_id, document_id, chunk_index, content, embedding, metadata)
                   VALUES ($1, $2, $3, $4, $5, $6::vector, '{}'::jsonb)""",
                [(uuid.uuid4(), org_large, doc_foreign, i, foreign_texts[i], v_foreign[i]) for i in range(len(foreign_only_codes))],
            )
            await conn.execute(
                "UPDATE documents SET index_verified = TRUE, stato = 'indicizzata' WHERE id = $1",
                doc_foreign,
            )

            await conn.execute("CREATE INDEX idx_bench_tmp_fts ON document_chunks USING gin (to_tsvector('simple', content))")
            await conn.execute("ANALYZE document_chunks")
            bench_results["ephemeral_fts_index_bytes"] = await conn.fetchval(
                "SELECT pg_relation_size('idx_bench_tmp_fts'::regclass)"
            )
            for t_label, oid, exp_prefix in (("small_100", org_small, "Servizio Piccolo"), ("large_4000", org_large, "Servizio Grande")):
                times_ms = []
                hit3_count = 0
                fact_cov_count = 0
                tenant_leaks = 0
                plan_lines = []
                cpu0 = time.process_time()
                for rep in range(3):
                    for qi in range(n_codes):
                        c = codes[qi]
                        if rep == 0 and qi == 0:
                            ex = await conn.fetch("EXPLAIN (ANALYZE, BUFFERS) " + sql_fts_cmp, oid, c, 9)
                            plan_lines = [r[0] for r in ex]
                        t0 = time.perf_counter()
                        rows = await conn.fetch(sql_fts_cmp, oid, c, 9)
                        times_ms.append((time.perf_counter() - t0) * 1000.0)
                        if any(r["organization_id"] != oid for r in rows):
                            tenant_leaks += 1
                        expected_marker = f"{c} | {exp_prefix} {c} |"
                        if any(expected_marker in r["content"] for r in rows[:3]):
                            hit3_count += 1
                        if any(expected_marker in r["content"] for r in rows):
                            fact_cov_count += 1
                bench_results["modes"][f"{t_label}__fts_simple_gin"] = {
                    "queries": len(times_ms),
                    "repeats": 3,
                    "p50_ms": round(statistics.median(times_ms), 3),
                    "p95_ms": round(statistics.quantiles(times_ms, n=100)[94], 3),
                    "cpu_seconds": round(time.process_time() - cpu0, 3),
                    "peak_rss_mb": _peak_rss_mb(),
                    "hit_at_3": round(hit3_count / len(times_ms), 4),
                    "fact_coverage": round(fact_cov_count / len(times_ms), 4),
                    "tenant_leaks": tenant_leaks,
                    "isolation_measured": True,
                    "uses_gin": any("idx_bench_tmp_fts" in ln for ln in plan_lines),
                    "explain_analyze_buffers": plan_lines,
                }

            # Real cross-tenant negative probes: query org_small for codes existing ONLY in org_large
            neg_leaks = {"app_exact_code_regex": 0, "fts_simple_gin": 0, "planner_default_vec": 0}
            for qi, c in enumerate(foreign_only_codes):
                pat = f"(^|[^[:alnum:]_-])({c})([^[:alnum:]_-]|$)"
                r_reg = await conn.fetch(sql_regex_app, org_small, q_foreign[qi], 9, pat)
                if any(r["organization_id"] != org_small or c in r["content"] for r in r_reg):
                    neg_leaks["app_exact_code_regex"] += 1
                r_fts = await conn.fetch(sql_fts_cmp, org_small, c, 9)
                if any(r["organization_id"] != org_small or c in r["content"] for r in r_fts):
                    neg_leaks["fts_simple_gin"] += 1
                r_vec = await conn.fetch(sql_vec_app, org_small, q_foreign[qi], 3)
                if any(r["organization_id"] != org_small or c in r["content"] for r in r_vec):
                    neg_leaks["planner_default_vec"] += 1
            bench_results["cross_tenant_negative_probes"] = {
                "foreign_codes_tested": len(foreign_only_codes),
                "leaks_by_strategy": neg_leaks,
                "total_leaks": sum(neg_leaks.values()),
            }
            return bench_results
    finally:
        await pool.close()


async def run_isolated(
    *,
    mode: str,
    pytest_targets: list[str],
    junit_name: str,
    bench_out: str,
    timeout_sec: int = 900,
    use_postgres_session_user: bool = False,
) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    docker_meta = _verify_local_docker()
    name = "phase_a_closure_" + uuid.uuid4().hex[:16]
    pg_user = "postgres" if use_postgres_session_user else name
    password = secrets.token_hex(24)

    cid = _docker(
        "run", "-d", "--rm", "--pull=never",
        "--name", name,
        "--memory=1g", "--cpus=2",
        "--tmpfs", "/var/lib/postgresql/data",
        "-p", "127.0.0.1::5432",
        "-e", "POSTGRES_DB=" + name,
        "-e", "POSTGRES_USER=" + pg_user,
        "-e", "POSTGRES_PASSWORD=" + password,
        PINNED_IMAGE,
        "-c", "cluster_name=" + name,
    )
    lifecycle: dict[str, Any] = {
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "docker_meta": docker_meta,
        "container_id": cid,
        "container_name": name,
        "pg_user": pg_user,
        "verified_empty_before_ddl": False,
        "removed_verified": False,
    }
    exit_code = 1
    try:
        addr, port = _docker("port", cid, "5432/tcp").rsplit(":", 1)
        if addr != "127.0.0.1":
            raise RuntimeError(f"Non-loopback port bind: {addr}:{port}")
        lifecycle["loopback_port"] = int(port)

        conn = None
        for _ in range(60):
            try:
                conn = await asyncpg.connect(
                    host=addr, port=int(port), database=name, user=pg_user, password=password,
                    ssl=False, timeout=2.0,
                )
                break
            except (OSError, asyncpg.CannotConnectNowError, asyncpg.ConnectionDoesNotExistError):
                await asyncio.sleep(0.5)
        if conn is None:
            raise RuntimeError("Isolated PG container failed to accept connections")

        try:
            verified = await conn.fetchval(
                """SELECT current_database()=$1
                      AND current_user=$2
                      AND current_setting('cluster_name')=$1
                      AND NOT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname='public')""",
                name,
                pg_user,
            )
            if not verified:
                raise RuntimeError("Pre-DDL instance identity/emptiness verification FAILED")
            lifecycle["verified_empty_before_ddl"] = True
            if pg_user != "postgres":
                # Role required by repository test fixtures (NOLOGIN, ephemeral container only)
                await conn.execute("CREATE ROLE postgres NOLOGIN")
        finally:
            await conn.close()

        dsn = f"postgresql://{pg_user}:{password}@{addr}:{port}/{name}"
        if mode == "pytest":
            child_env = _allowlisted_child_env(dsn, addr, port, pg_user, password)
            junit_path = OUT_DIR / junit_name
            cmd = [
                sys.executable, "-m", "pytest", "-v", "--tb=short",
                f"--junitxml={junit_path}",
                *pytest_targets,
            ]
            t0 = time.perf_counter()
            res = subprocess.run(cmd, env=child_env, capture_output=True, timeout=timeout_sec)
            elapsed = round(time.perf_counter() - t0, 2)
            out_txt = (res.stdout + res.stderr).decode("utf-8", errors="replace").replace(password, "[REDACTED]").replace(dsn, "[REDACTED_DSN]")
            log_path = OUT_DIR / (junit_name.replace(".xml", ".log"))
            log_path.write_text(out_txt, encoding="utf-8")
            print(out_txt[-6000:])
            print(f"CLOSURE_PYTEST_EXIT={res.returncode} elapsed={elapsed}s junit={junit_path}")
            lifecycle["pytest_exit_code"] = res.returncode
            lifecycle["pytest_elapsed_s"] = elapsed
            lifecycle["pytest_targets"] = pytest_targets
            exit_code = res.returncode
        elif mode == "bench":
            report = await _run_real_app_query_benchmark(dsn, addr, port, name, password)
            out_p = OUT_DIR / bench_out
            out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            for k, v in report["modes"].items():
                print(
                    f"  [{k:34s}] p50={v['p50_ms']:6.2f}ms p95={v['p95_ms']:6.2f}ms "
                    f"hit3={v['hit_at_3']*100:5.1f}% cov={v['fact_coverage']*100:5.1f}% leaks={v['tenant_leaks']}"
                )
            print(f"CLOSURE_PG_BENCH_OK out={out_p}")
            exit_code = 0
        else:
            raise ValueError(f"Unknown mode: {mode}")
    finally:
        # Remove ONLY the ephemeral container ID created by this run and verify removal
        try:
            _docker("stop", "--time=3", cid)
        except Exception:
            try:
                _docker("rm", "-f", cid)
            except Exception:
                pass
        for _ in range(80):
            remaining = _docker("ps", "-a", "-q", "--filter", f"id={cid}")
            if not remaining:
                lifecycle["removed_verified"] = True
                break
            await asyncio.sleep(0.25)
        lifecycle["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        lc_file = OUT_DIR / f"pg_container_lifecycle_{mode}_{junit_name.replace('.xml','')}.json"
        lc_file.write_text(json.dumps(lifecycle, indent=2) + "\n", encoding="utf-8")
        print(f"CONTAINER_REMOVED_VERIFIED={lifecycle['removed_verified']} cid={cid[:12]}")
    return exit_code


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("pytest", "bench"), required=True)
    parser.add_argument("--junit", default="pg_suite.xml")
    parser.add_argument("--bench-out", default="pg_real_app_query_bench.json")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument(
        "--pg-session-user-postgres",
        action="store_true",
        help="Use session_user=postgres inside the ephemeral container (needed for migration 093 c24_quota_trust_epoch tests).",
    )
    parser.add_argument("targets", nargs="*")
    args = parser.parse_args()
    rc = asyncio.run(
        run_isolated(
            mode=args.mode,
            pytest_targets=args.targets,
            junit_name=args.junit,
            bench_out=args.bench_out,
            timeout_sec=args.timeout,
            use_postgres_session_user=args.pg_session_user_postgres,
        )
    )
    raise SystemExit(rc)


if __name__ == "__main__":
    main()
