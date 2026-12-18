"""Activity 2 — PostgreSQL verification of OCR review surface, spoof resistance,
independent verified-source usability, and controlled-text replacement/reindex."""

from __future__ import annotations

import hashlib
import uuid

import pytest

from src.core.ai_reliability.fact_contract import extract_verified_facts_from_chunks
from src.whatsapp.repository import Repository


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
async def entitled_org(pg_pool, sample_org):
    await pg_pool.execute(
        "UPDATE organizations SET plan='business', subscription_status='active', "
        "current_period_start=now()-interval '1 day', current_period_end=now()+interval '29 days', "
        "subscription_id='sub_OcrFlowTest01' WHERE id=$1",
        sample_org["id"],
    )


def _vec(seed: float = 0.02) -> list[float]:
    return [seed] * 384


async def test_ocr_review_flag_spoof_resistance_verified_sibling_and_replacement_reindex(pg_pool, sample_org):
    repo = Repository(pg_pool)
    org_id = sample_org["id"]

    # 1. Publish a scanned PDF document with ocr_pages=2 AND a spoofed client flag
    #    attempting to mark ocr_review_required=False. Server MUST derive True from ocr_pages > 0.
    scan_bytes = b"%PDF-1.4 scanned-binary-stub"
    claim_scan = await repo.doc_repo.begin_index(
        org_id,
        "listino-scansionato.pdf",
        uuid.uuid4(),
        hashlib.sha256(scan_bytes).hexdigest(),
        tipo="documento",
        fonte="upload",
        file_bytes=len(scan_bytes),
        file_sha256=hashlib.sha256(scan_bytes).hexdigest(),
    )
    scan_doc = await repo.doc_repo.publish_index(
        org_id,
        claim_scan["document"]["id"],
        claim_scan["token"],
        claim_scan["fence"],
        ["COD-SCAN1 | Taglio uomo | 15 EUR"],
        [_vec(0.05)],
        {
            "ocr_pages": 2,
            "ocr_review_required": False,  # hostile/spoofed value must be ignored server-side
            "estrazione": "ocr",
        },
    )

    # 2. Publish an independent verified native textual PDF in the same tenant
    native_bytes = b"%PDF-1.4 native-textual-listino"
    claim_native = await repo.doc_repo.begin_index(
        org_id,
        "listino-verificato.pdf",
        uuid.uuid4(),
        hashlib.sha256(native_bytes).hexdigest(),
        tipo="documento",
        fonte="upload",
        file_bytes=len(native_bytes),
        file_sha256=hashlib.sha256(native_bytes).hexdigest(),
    )
    native_doc = await repo.doc_repo.publish_index(
        org_id,
        claim_native["document"]["id"],
        claim_native["token"],
        claim_native["fence"],
        ["COD-NAT1 | Piega donna verificata | 28 EUR"],
        [_vec(0.05)],
        {"ocr_pages": 0, "estrazione": "pdfplumber"},
    )

    # 3. Verify list_sources returns server-derived OCR review metadata
    sources = await repo.doc_repo.list_sources(org_id)
    by_id = {str(s["id"]): s for s in sources}
    scan_entry = by_id[str(scan_doc["id"])]
    native_entry = by_id[str(native_doc["id"])]

    assert scan_entry["ocr_pages"] == 2
    assert scan_entry["ocr_review_required"] is True
    assert scan_entry["ocr_review_reason"] == "scanned_ocr_unverified"

    assert native_entry["ocr_pages"] == 0
    assert native_entry["ocr_review_required"] is False
    assert native_entry["ocr_review_reason"] is None

    # 4. Retrieval marks scanned chunk with metadata.ocr_review_required=True while
    #    verified native doc stays usable; fact extraction refuses unverified OCR facts
    #    and preserves facts from the independent verified native source.
    hits = await repo.doc_repo.search_similar(org_id, _vec(0.05), k=5)
    assert len(hits) >= 2
    scan_hits = [h for h in hits if str(h["document_id"]) == str(scan_doc["id"])]
    native_hits = [h for h in hits if str(h["document_id"]) == str(native_doc["id"])]
    assert scan_hits and scan_hits[0]["metadata"].get("ocr_review_required") is True
    assert native_hits and not native_hits[0]["metadata"].get("ocr_review_required")

    facts = extract_verified_facts_from_chunks(
        str(org_id), hits, frozen_clock_iso="2026-12-18T10:00:00+01:00"
    )
    assert not any("cod-scan1" in f.subject.lower() for f in facts), "Unverified OCR chunk must never authorize commercial price facts"
    assert any("cod-nat1" in f.subject.lower() and str(f.value) == "28" for f in facts), "Independent verified native doc must remain usable"

    # 5. Record knowledge_epoch before replacement, then replace scanned PDF with
    #    controlled verified text via begin_index(document_id=...) + publish_index
    async with pg_pool.acquire() as conn:
        epoch_before = await conn.fetchval(
            "SELECT knowledge_epoch FROM organizations WHERE id=$1", org_id
        )

    controlled_bytes = b"COD-SCAN1 | Taglio uomo controllato | 18 EUR"
    claim_replace = await repo.doc_repo.begin_index(
        org_id,
        "listino-scansionato.pdf",
        uuid.uuid4(),
        hashlib.sha256(controlled_bytes).hexdigest(),
        tipo="documento",
        fonte="replacement_controlled_text",
        document_id=scan_doc["id"],
        file_bytes=len(controlled_bytes),
        file_sha256=hashlib.sha256(controlled_bytes).hexdigest(),
    )
    replaced_doc = await repo.doc_repo.publish_index(
        org_id,
        claim_replace["document"]["id"],
        claim_replace["token"],
        claim_replace["fence"],
        ["COD-SCAN1 | Taglio uomo controllato | 18 EUR"],
        [_vec(0.05)],
        {"ocr_pages": 0, "estrazione": "controlled_text"},
    )
    assert replaced_doc["revision"] > scan_doc["revision"]

    async with pg_pool.acquire() as conn:
        epoch_after = await conn.fetchval(
            "SELECT knowledge_epoch FROM organizations WHERE id=$1", org_id
        )
    assert epoch_after > epoch_before

    # 6. Verify OCR review flag is cleared and the controlled replacement now yields verified facts
    sources_after = await repo.doc_repo.list_sources(org_id)
    updated_entry = {str(s["id"]): s for s in sources_after}[str(scan_doc["id"])]
    assert updated_entry["ocr_pages"] == 0
    assert updated_entry["ocr_review_required"] is False
    assert updated_entry["ocr_review_reason"] is None

    hits_after = await repo.doc_repo.search_similar(org_id, _vec(0.05), k=5)
    replaced_hits = [h for h in hits_after if str(h["document_id"]) == str(scan_doc["id"])]
    assert replaced_hits and not replaced_hits[0]["metadata"].get("ocr_review_required")
    facts_after = extract_verified_facts_from_chunks(
        str(org_id), hits_after, frozen_clock_iso="2026-12-18T10:00:00+01:00"
    )
    assert any("cod-scan1" in f.subject.lower() and str(f.value) == "18" for f in facts_after)
