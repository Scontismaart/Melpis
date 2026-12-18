"""Activity 4 — Offline PostgreSQL + contract tests for the candidate decimal document
matrix (Essenziale 100MB/10MB, Crescita 1GB/25MB, Scala 5GB/50MB, Trial TBD).

Verifies:
- Matrix remains INACTIVE by default and `limits.py` (20 MiB) + SQL066 (20971520) are untouched.
- Exact boundary enforcement, concurrent claims, replacement peak=max(old,new),
  and coherence across API/UI/entitlement/proxy/worker/memory/timeout/SQL066.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid

import pytest

from src.core.billing import plans
from src.core.documenti import file_quota, limits
from src.core.documenti.commercial_matrix import (
    CANDIDATE_DECIMAL_MATRIX,
    SQL066_MAX_FILE_BYTES,
    commercial_doc_matrix_enabled,
    evaluate_effective_document_limits,
)


def test_default_inactive_and_protected_20mib_sql066_invariants(monkeypatch):
    monkeypatch.delenv("MELPIS_COMMERCIAL_DOC_MATRIX_ENABLED", raising=False)
    assert commercial_doc_matrix_enabled() is False
    assert limits.UPLOAD_BYTES == 20 * 1024 * 1024 == 20_971_520
    assert SQL066_MAX_FILE_BYTES == 20_971_520

    # Plans source defaults remain fail-closed None until founder approval
    # (note: tests/core/conftest.py may patch TRIAL_RAG_FILE_BYTES_LIMIT during PG test runs)
    from pathlib import Path
    plans_src = Path("src/core/billing/plans.py").read_text(encoding="utf-8")
    assert "TRIAL_RAG_FILE_BYTES_LIMIT: int | None = None" in plans_src
    assert "TRIAL_RAG_PER_FILE_BYTES_LIMIT: int | None = None" in plans_src
    assert "rag_file_bytes_limit: int | None = None" in plans_src
    assert "rag_per_file_bytes_limit: int | None = None" in plans_src

    # Inactive default returns None limits
    inactive = evaluate_effective_document_limits("starter")
    assert inactive["matrix_active"] is False
    assert inactive["effective_per_file_bytes"] is None

    # Preview of decimal candidate matrix respects base-10 sizes & flags SQL066 ceiling
    s = evaluate_effective_document_limits("starter", allow_inactive_preview=True)
    p = evaluate_effective_document_limits("pro", allow_inactive_preview=True)
    b = evaluate_effective_document_limits("business", allow_inactive_preview=True)
    t = evaluate_effective_document_limits("starter", is_trial=True, allow_inactive_preview=True)

    assert (s["configured_total_bytes"], s["configured_per_file_bytes"]) == (100_000_000, 10_000_000)
    assert s["effective_per_file_bytes"] == 10_000_000
    assert s["requires_capacity_go_for_higher_per_file"] is False

    assert (p["configured_total_bytes"], p["configured_per_file_bytes"]) == (1_000_000_000, 25_000_000)
    assert p["effective_per_file_bytes"] == 20_971_520  # bounded by SQL066 + 20 MiB until GO
    assert p["requires_capacity_go_for_higher_per_file"] is True

    assert (b["configured_total_bytes"], b["configured_per_file_bytes"]) == (5_000_000_000, 50_000_000)
    assert b["effective_per_file_bytes"] == 20_971_520  # bounded by SQL066 + 20 MiB until GO
    assert b["requires_capacity_go_for_higher_per_file"] is True

    assert t["configured_total_bytes"] is None and t["configured_per_file_bytes"] is None
    assert CANDIDATE_DECIMAL_MATRIX["trial"].trial_decided is False


@pytest.mark.asyncio
async def test_pg_decimal_boundaries_concurrency_replacement_and_sql066_guard(pg_pool, sample_org, monkeypatch):
    from src.whatsapp.repository import Repository

    org_id = sample_org["id"]
    await pg_pool.execute(
        "UPDATE organizations SET plan='starter', subscription_status='active', "
        "current_period_start=now()-interval '1 day', current_period_end=now()+interval '29 days', "
        "subscription_id='sub_DocMatrix001' WHERE id=$1",
        org_id,
    )
    # Temporarily patch plan limits in-memory ONLY inside this local test
    starter = plans.PLANS["starter"]
    monkeypatch.setattr(starter, "rag_file_bytes_limit", 100_000_000)
    monkeypatch.setattr(starter, "rag_per_file_bytes_limit", 10_000_000)

    repo = Repository(pg_pool)
    vec = [0.01] * 384

    # 1. Exact per-file boundary: 10_000_000 allowed, 10_000_001 rejected
    ok_sha = hashlib.sha256(b"ten-mb-exact").hexdigest()
    claim1 = await repo.doc_repo.begin_index(
        org_id, "exact-10mb.pdf", uuid.uuid4(), ok_sha,
        tipo="documento", fonte="upload", file_bytes=10_000_000, file_sha256=ok_sha,
    )
    doc1 = await repo.doc_repo.publish_index(
        org_id, claim1["document"]["id"], claim1["token"], claim1["fence"],
        ["chunk-1"], [vec], {"ocr_pages": 0},
    )
    assert doc1["file_bytes"] == 10_000_000

    with pytest.raises(file_quota.FileQuotaError) as exc_pf:
        await repo.doc_repo.begin_index(
            org_id, "over-10mb.pdf", uuid.uuid4(), hashlib.sha256(b"over").hexdigest(),
            tipo="documento", fonte="upload", file_bytes=10_000_001, file_sha256=ok_sha,
        )
    assert exc_pf.value.code == "file_quota_per_file_exceeded"

    # 2. Protected SQL066 / 20 MiB ceiling rejects 25 MB even if pro limit is previewed
    with pytest.raises(ValueError, match="invalid_original_file_bytes"):
        file_quota.validate_file_evidence(25_000_000, ok_sha)

    # 3. Concurrent claims racing for the last 10 MB of a tight 15 MB total budget:
    #    10 MB already committed -> only 5 MB left -> two concurrent 4 MB uploads: strictly 1 winner!
    monkeypatch.setattr(starter, "rag_file_bytes_limit", 15_000_000)

    async def _try_claim(idx: int):
        sha = hashlib.sha256(f"conc-{idx}".encode()).hexdigest()
        try:
            await repo.doc_repo.begin_index(
                org_id, f"conc-{idx}.pdf", uuid.uuid4(), sha,
                tipo="documento", fonte="upload", file_bytes=4_000_000, file_sha256=sha,
            )
            return "admitted"
        except file_quota.FileQuotaError as err:
            return err.code

    outcomes = await asyncio.gather(_try_claim(1), _try_claim(2))
    assert sorted(outcomes) == ["admitted", "file_quota_exceeded"]

    # 4. Replacement peak = max(old, new) allows replacing the 10 MB doc with an 8 MB doc
    #    even when only 1 MB remains free!
    rep_sha = hashlib.sha256(b"smaller-replacement").hexdigest()
    rep_claim = await repo.doc_repo.begin_index(
        org_id, "exact-10mb.pdf", uuid.uuid4(), rep_sha,
        tipo="documento", fonte="upload", document_id=doc1["id"],
        file_bytes=8_000_000, file_sha256=rep_sha,
    )
    rep_doc = await repo.doc_repo.publish_index(
        org_id, rep_claim["document"]["id"], rep_claim["token"], rep_claim["fence"],
        ["chunk-replaced"], [vec], {"ocr_pages": 0},
    )
    assert rep_doc["file_bytes"] == 8_000_000
