"""Synthetic-only PDF/storage diagnostic. Requires local Docker and pinned offline assets.

Measures PostgreSQL 17 + pgvector table and HNSW index growth for both full
in-DB chunk text storage and an R2-text-offload counterfactual (retaining only
a short object key + 384-dim vector + metadata in PostgreSQL).
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.core.documenti.chunking import chunk_testo
from src.core.documenti.embedding_assets import OfflineOnnxEncoder
from src.core.documenti.safe_extraction import extract_document


def fixture(pages, rows, compressed, embed_image_bytes=0):
    with fitz.open() as pdf:
        for i in range(pages):
            page = pdf.new_page()
            for j in range(rows):
                page.insert_text(
                    (32, 32 + j * 16),
                    f"Servizio {i}-{j} su prenotazione. Durata {30+j} minuti, costo {40+i} euro. Politica disdetta 24h.",
                )
            page.clean_contents()
            if embed_image_bytes and i == 0:
                side = int((embed_image_bytes / 3) ** 0.5)
                pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, side, side), False)
                pix.clear_with(128)
                page.insert_image(fitz.Rect(32, 700, 132, 780), pixmap=pix)
        return pdf.tobytes(deflate=compressed, garbage=4)


def docker(*args, sql=None):
    return subprocess.run(
        ["docker", *args],
        input=sql,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=180,
    ).stdout.strip()


def measure(encoder, label, pages, rows, compressed, embed_image_bytes=0):
    pdf = fixture(pages, rows, compressed, embed_image_bytes)
    start = time.monotonic()
    extracted = extract_document(pdf, "synthetic.pdf")
    chunks = [chunk for page in extracted["page_texts"] for chunk in chunk_testo(page)]
    parsed = time.monotonic()
    vectors = []
    for i in range(0, len(chunks), 16):
        vectors.extend(encoder.encode(chunks[i:i + 16], "passage"))
    embedded = time.monotonic()
    # Synthetic text only. Hex encoding keeps text outside SQL syntax.
    sql = r"""
SET search_path TO public, extensions;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TEMP TABLE probe_full(id uuid default gen_random_uuid(), organization_id uuid,
 document_id uuid, chunk_index int, content text, embedding vector(384),
 metadata jsonb default '{}', created_at timestamptz default now(), primary key(id));
CREATE INDEX probe_full_org_doc_idx ON probe_full(organization_id, document_id);
CREATE INDEX probe_full_hnsw_idx ON probe_full USING hnsw(embedding vector_cosine_ops);
CREATE TEMP TABLE probe_no_text(id uuid default gen_random_uuid(), organization_id uuid,
 document_id uuid, chunk_index int, r2_key text, embedding vector(384),
 metadata jsonb default '{}', created_at timestamptz default now(), primary key(id));
CREATE INDEX probe_nt_org_doc_idx ON probe_no_text(organization_id, document_id);
CREATE INDEX probe_nt_hnsw_idx ON probe_no_text USING hnsw(embedding vector_cosine_ops);
CREATE TEMP TABLE incoming(i int, hextext text, v vector(384));
COPY incoming FROM STDIN;
"""
    sql += "".join(
        f"{i}\t{s.encode().hex()}\t{json.dumps(v, allow_nan=False)}\n"
        for i, (s, v) in enumerate(zip(chunks, vectors, strict=True))
    )
    sql += r"""\.
INSERT INTO probe_full(organization_id, document_id, chunk_index, content, embedding)
 SELECT '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002',
 i, convert_from(decode(hextext, 'hex'), 'UTF8'), v FROM incoming;
INSERT INTO probe_no_text(organization_id, document_id, chunk_index, r2_key, embedding)
 SELECT '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002',
 i, 't/org1/doc2/c/' || i, v FROM incoming;
SELECT json_build_object(
 'chunks', (SELECT count(*) FROM probe_full),
 'raw_text_bytes', (SELECT sum(octet_length(content)) FROM probe_full),
 'raw_vec_bytes', (SELECT sum(pg_column_size(embedding)) FROM probe_full),
 'full_total_bytes', pg_total_relation_size('probe_full'),
 'full_table_bytes', pg_table_size('probe_full'),
 'full_indexes_bytes', pg_indexes_size('probe_full'),
 'full_hnsw_bytes', pg_relation_size('probe_full_hnsw_idx'),
 'no_text_total_bytes', pg_total_relation_size('probe_no_text'),
 'no_text_table_bytes', pg_table_size('probe_no_text'),
 'no_text_hnsw_bytes', pg_relation_size('probe_nt_hnsw_idx')
);
"""
    result = json.loads(
        docker("exec", "-i", CONTAINER, "psql", "-XqAt", "-U", "postgres", "-v", "ON_ERROR_STOP=1", sql=sql)
    )
    assert result["chunks"] == len(chunks)
    saved_pct = round((1 - result["no_text_total_bytes"] / result["full_total_bytes"]) * 100, 1)
    result.update(
        label=label,
        pages=pages,
        rows=rows,
        compressed=compressed,
        pdf_bytes=len(pdf),
        parse_s=round(parsed - start, 3),
        encode_s=round(embedded - parsed, 3),
        load_including_docker_s=round(time.monotonic() - embedded, 3),
        pg_saved_by_r2_text_pct=saved_pct,
    )
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if os.getenv("DOCKER_HOST") or not endpoint.startswith(("npipe:////./pipe/", "unix:///")):
        raise SystemExit("Local Docker only")
    model = OfflineOnnxEncoder()
    CONTAINER = docker(
        "run", "-d", "--rm", "--pull=never", "--network", "none",
        "--memory=1g", "--cpus=2", "--tmpfs", "/var/lib/postgresql/data",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "pgvector/pgvector:pg17",
        "-c", "listen_addresses=",
    )
    try:
        for _ in range(60):
            if docker("exec", CONTAINER, "cat", "/proc/1/comm") == "postgres":
                break
            time.sleep(0.5)
        else:
            raise TimeoutError("Temporary DB startup")
        cases = [
            ("small_10p_compressed", 10, 5, True, 0),
            ("medium_40p_compressed", 40, 32, True, 0),
            ("medium_40p_uncompressed", 40, 32, False, 0),
            ("medium_40p_with_3mb_image", 40, 32, False, 3_000_000),
            ("large_100p_compressed", 100, 32, True, 0),
        ]
        for settings in cases:
            measure(model, *settings)
    finally:
        docker("stop", CONTAINER)
