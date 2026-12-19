"""Offline diagnostic only. Creates its own ephemeral, pinned local PG instance."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import statistics
import subprocess
import time
import uuid

import asyncpg
from src.core.documenti.embedding_assets import OfflineOnnxEncoder

IMAGE = "sha256:ac08538c6f8b9904c33c8224c5e5706dbe760aca29db1d096972b4052c22a75d"
REPORT = Path("eval/ai_reliability/artifacts/pg_bis.json")


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=60).strip()


async def isolated(*, test_suite=False):
    if os.getenv("DOCKER_HOST") or not docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    ).startswith(("npipe:////./pipe/", "unix:///var/run/docker.sock")):
        raise RuntimeError("local Docker required")
    if docker("image", "inspect", IMAGE, "--format", "{{.Id}}") != IMAGE:
        raise RuntimeError("missing pinned local image")
    name = "bis_" + uuid.uuid4().hex
    password = secrets.token_hex(24)
    cid = docker("run", "-d", "--rm", "--pull=never", "--name", name,
                 "--memory=1g", "--cpus=2", "--tmpfs", "/var/lib/postgresql/data",
                 "-p", "127.0.0.1::5432", "-e", "POSTGRES_DB=" + name,
                 "-e", "POSTGRES_USER=" + name, "-e", "POSTGRES_PASSWORD=" + password,
                 IMAGE, "-c", "cluster_name=" + name)
    try:
        addr, port = docker("port", cid, "5432/tcp").rsplit(":", 1)
        if addr != "127.0.0.1":
            raise RuntimeError("loopback required")
        for _ in range(60):
            try:
                db = await asyncpg.connect(host=addr, port=int(port), database=name,
                                           user=name, password=password, ssl=False, timeout=2)
                break
            except (OSError, asyncpg.CannotConnectNowError, asyncpg.ConnectionDoesNotExistError):
                await asyncio.sleep(.5)
        else:
            raise RuntimeError("isolated instance not ready")
        try:
            if not await db.fetchval("""SELECT current_database()=$1 AND current_user=$1
                AND current_setting('cluster_name')=$1 AND NOT EXISTS
                (SELECT 1 FROM pg_tables WHERE schemaname='public')""", name):
                raise RuntimeError("unexpected instance")
            if test_suite:
                await db.execute("CREATE ROLE postgres NOLOGIN")
                import sys
                env = {**os.environ, "TEST_DB_DSN": f"postgresql://{name}:{password}@{addr}:{port}/{name}"}
                args = [sys.executable, "-m", "pytest", "-q", "--tb=short",
                        "eval/ai_reliability/v2/test_projection.py", "tests/core/guardrails", "tests/core/test_rag_context.py",
                        "tests/unit/test_b02_retrieval_contract.py", "tests/unit/guardrails",
                        "tests/unit/test_inbound_processor_orchestrator.py",
                        *sorted(map(str, Path("tests/unit").glob("test_abis*.py"))),
                        *sorted(map(str, Path("tests/unit").glob("test_ai_reliability*.py")))]
                result = subprocess.run(args, env=env, capture_output=True, timeout=840)
                print((result.stdout+result.stderr).decode("utf8", errors="replace").replace(password,"[redacted]"))
                return result.returncode
            report = await measure(db)
            REPORT.write_text(json.dumps(report, indent=2), encoding="utf8")
        finally:
            await db.close()
    finally:
        docker("stop", "--time=2", cid)


def vec(v):
    return "[" + ",".join(map(str, v)) + "]"


BASE = """SELECT c.id,c.content, c.embedding <=> $2::vector AS dist
FROM document_chunks c JOIN documents d ON c.document_id=d.id AND d.organization_id=c.organization_id
WHERE c.organization_id=$1 AND d.is_active AND d.index_verified AND d.stato='indicizzata'"""
VECTOR = BASE + " ORDER BY c.embedding <=> $2::vector LIMIT 10"
LEX = BASE.replace("c.embedding <=> $2::vector", "0") + """
AND to_tsvector('simple',c.content) @@ plainto_tsquery('simple',$2)
ORDER BY c.id LIMIT 10"""
TRGM = BASE.replace("c.embedding <=> $2::vector", "0") + """
AND c.content % $2 ORDER BY similarity(c.content,$2) DESC,c.id LIMIT 10"""
HYBRID = f"""WITH v AS ({VECTOR}), l AS ({LEX.replace('$2','$3')}),
t AS ({TRGM.replace('$2','$4')}), ranks AS (
SELECT id,row_number() over(order by dist,id) r FROM v UNION ALL
SELECT id,row_number() over(order by id) FROM l UNION ALL
SELECT id,row_number() over(order by similarity(content,$4) desc,id) FROM t)
SELECT id FROM ranks GROUP BY id ORDER BY sum(1.0/(60+r)) DESC,id LIMIT 10"""


async def measure(db):
    await db.execute("""
        CREATE EXTENSION vector; CREATE EXTENSION pg_trgm;
        CREATE TABLE documents(id int PRIMARY KEY,organization_id int NOT NULL,
            is_active bool,index_verified bool,stato text);
        CREATE TABLE document_chunks(id int PRIMARY KEY,organization_id int NOT NULL,
            document_id int REFERENCES documents,content text,embedding vector(384));
        INSERT INTO documents SELECT i,i,true,true,'indicizzata' FROM generate_series(1,3) i;
        INSERT INTO documents VALUES (4,1,false,true,'indicizzata'),(5,1,true,false,'indicizzata');
    """)
    enc = OfflineOnnxEncoder()
    n = 100
    texts = [f"Servizio XB{i:04} taglio durata {30+i} minuti prezzo {20+i} EUR" for i in range(n)]
    queries = [f"Quanto costa il taglio XB{i:04}?" for i in range(n)]
    def encode(xs, kind):
        return [vec(v) for i in range(0,n,16) for v in enc.encode(xs[i:i+16],kind)]
    vs = encode(texts,"passage")
    qs = encode(queries,"query")
    # Repeat distractor vectors across tenants to stress approximate post-filtering.
    rows = [(doc*10000+i, min(doc,3) if doc<4 else 1,doc,texts[i%n],vs[i%n])
            for doc,count in [(3,4000),(2,400),(1,n),(4,n),(5,n)] for i in range(count)]
    await db.executemany("INSERT INTO document_chunks VALUES($1,$2,$3,$4,$5)", rows)
    await db.execute("""
        CREATE INDEX scope ON document_chunks(organization_id,document_id);
        CREATE INDEX ann ON document_chunks USING hnsw(embedding vector_cosine_ops);
        CREATE INDEX lex ON document_chunks USING gin(to_tsvector('simple',content));
        CREATE INDEX trgm ON document_chunks USING gin(content gin_trgm_ops);
        ANALYZE;""")
    result = dict(image=IMAGE,version=await db.fetchval("SELECT version()"),
                  vector=await db.fetchval("SELECT extversion FROM pg_extension WHERE extname='vector'"),
                  bytes={k:await db.fetchval("SELECT pg_relation_size($1::regclass)", k)
                         for k in ["document_chunks","scope","ann","lex","trgm"]})
    for tenant in [1,3]:
        ref = []
        for mode,sql in [("exact",VECTOR),("planner",VECTOR),("hnsw",VECTOR),
                         ("iterative",VECTOR),("fts",LEX),("trgm",TRGM),("rrf",HYBRID)]:
            times, hits, recalls, equal = [], [], [], []
            async with db.transaction():
                if mode=="exact":
                    await db.execute("SET LOCAL enable_indexscan=off")
                if mode in ("hnsw","iterative"):
                    await db.execute("SET LOCAL enable_seqscan=off; SET LOCAL enable_sort=off; SET LOCAL enable_bitmapscan=off")
                if mode=="iterative":
                    await db.execute("SET LOCAL hnsw.iterative_scan='strict_order'")
                for i in range(n*3):
                    j = i%n
                    code = f"XB{j:04}"
                    args = {"fts":(tenant,code),"trgm":(tenant,queries[j]),
                            "rrf":(tenant,qs[j],code,queries[j])}.get(mode,(tenant,qs[j]))
                    if not i:
                        plan = [r[0] for r in await db.fetch("EXPLAIN (ANALYZE, BUFFERS) "+sql,*args)]
                    start = time.perf_counter()
                    found = await db.fetch(sql,*args)
                    times.append((time.perf_counter()-start)*1000)
                    assert all(r["id"]//10000==tenant for r in found)
                    top = {r["id"]%100 for r in found[:3]}
                    if mode=="exact":
                        ref.append(top)
                    hits.append(j in top)
                    recalls.append(len(ref[i]&top)/len(ref[i]))
                    equal.append(top==ref[i])
            key = f"{tenant}_{mode}"
            result[key] = dict(plan=plan, uses_ann=any("using ann " in x for x in plan),
                p50_ms=statistics.median(times),p95_ms=statistics.quantiles(times,n=100)[94],
                code_hit3=statistics.mean(hits),unique_code_overlap=statistics.mean(recalls),
                equal_codes=statistics.mean(equal),queries=len(times))
            print(key, result[key]["uses_ann"],round(result[key]["p95_ms"],3),statistics.mean(hits),flush=True)
    return result


if __name__ == "__main__":
    asyncio.run(isolated())
