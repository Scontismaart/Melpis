from unittest.mock import AsyncMock, MagicMock

import fitz
import pytest

from src.core.ai_reliability.fact_contract import extract_verified_facts_from_chunks
from src.core.documenti.safe_extraction import extract_document
from src.core.documenti import safe_extraction


def test_native_column_order_and_mixed_scan(monkeypatch):
    monkeypatch.setenv("MELPIS_AI_REL_OCR_LAYOUT", "true")
    with fitz.open() as pdf:
        page = pdf.new_page()
        for x, column in [(30, ["Code", "X-4", "X-40"]), (160, ["Service", "Lissage", "Coupe"]),
                          (300, ["Prix (EUR)", "19,80", "32,60"]), (425, ["Conditions", "par adulte", "avec soin"])]:
            for i, cell in enumerate(column):
                page.insert_text((x, 50+i*25), cell)
        page = pdf.new_page()
        img = fitz.Pixmap(fitz.csRGB, fitz.IRect(0,0,50,50), False)
        img.clear_with(255)
        page.insert_image(fitz.Rect(10,10,80,80), pixmap=img)
        content = pdf.tobytes()
    monkeypatch.setattr(safe_extraction, "_ocr", lambda _: "23 EUR")
    result = extract_document(content, "test.pdf")
    assert result["scanned_pages"] == [2]
    text = result["page_texts"][0]
    assert "X-4 | Lissage | 19,80 | par adulte" in text
    assert "X-40 | Coupe | 32,60 | avec soin" in text
    facts = extract_verified_facts_from_chunks("shop", [dict(organization_id="shop", content=text)])
    assert [(f.subject,f.value,f.qualifiers) for f in facts] == [
        ("X-4 | Lissage","19.80",("par adulte",)), ("X-40 | Coupe","32.60",("avec soin",))]


def test_reordered_markdown_table_and_unsupported_rows():
    text = """| Preis | Code | Leistung | Einheit |
| --- | --- | --- | --- |
| 59,00 EUR | S-1 | Shiatsu | pro Person |
| 159 USD | S-9 | Massage | pro Person |
| 59 | 90 | 40 | USD |
| 45 EUR | Missing |
"""
    facts = extract_verified_facts_from_chunks("shop", [dict(organization_id="shop",content=text)])
    assert [(f.subject, f.value, f.qualifiers) for f in facts] == [("S-1 | Shiatsu","59.00",("pro Person",))]


@pytest.mark.asyncio
async def test_old_ocr_index_is_unverified_when_page_unknown(monkeypatch):
    from src.core.db.repositories.document_repo import DocumentRepository
    monkeypatch.setattr("src.core.documenti.access.rag_access", AsyncMock(return_value=True))
    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.fetch = AsyncMock(return_value=[
        dict(contains_scan=True, metadata={}),
        dict(contains_scan=True, metadata={"ocr_review_required":False}),
        dict(contains_scan=False, metadata={}),
    ])
    result = await DocumentRepository(pool).search_similar("shop",[1.0])
    assert [r["metadata"].get("ocr_review_required") for r in result] == [True,False,None]


@pytest.mark.parametrize("text", [
    "Abbiamo confermato il tuo tavolo.", "We have confirmed your reservation.",
    "Nous avons confirmé votre réservation.", "Wir haben Ihren Tisch bestätigt.",
    "Hemos confirmado tu reserva.",
])
def test_plural_booking_claim(text):
    from src.core.ai_reliability.guardrails_v2 import claims_booking_completion_v2
    assert claims_booking_completion_v2(text)


@pytest.mark.asyncio
async def test_exact_lookup_bound_and_scoped(monkeypatch):
    from src.core.db.repositories.document_repo import DocumentRepository
    monkeypatch.setattr("src.core.documenti.access.rag_access", AsyncMock(return_value=True))
    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.fetch = AsyncMock(return_value=[])
    repo = DocumentRepository(pool)
    await repo.search_similar("shop", [1.0], 9, exact_codes=["A-1","A-10"])
    sql, org, vector, limit, pattern = conn.fetch.await_args.args
    assert "A-1" not in sql and "A-1|A-10" in pattern
    assert "dc.content ~* $4" in sql and "d.organization_id = $1" in sql
    assert "dc.organization_id = $1" in sql and "d.index_verified = TRUE" in sql
    with pytest.raises(ValueError):
        await repo.search_similar("shop",[1.0],9,exact_codes=[".*"])
    assert conn.fetch.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["exact", "overflow", "scan", "missing", "foreign"])
async def test_runtime_lookup_without_vector_fallback(monkeypatch, kind):
    from src.core.documenti import rag_context
    monkeypatch.setenv("MELPIS_AI_REL_RUNTIME_V2","1")
    monkeypatch.setattr(rag_context, "rag_access", AsyncMock(return_value=True))
    repo = MagicMock()
    docs = repo.doc_repo
    docs.knowledge_version = AsyncMock(return_value=4)
    row = dict(content="Z-17 | Relax | 75 EUR", organization_id="other" if kind=="foreign" else "shop",
               metadata={"ocr_review_required":kind=="scan"})
    docs.search_similar = AsyncMock(return_value=[] if kind=="missing" else [row]*(9 if kind=="overflow" else 1))
    result = await rag_context.recupera_contesto_documenti("shop","Costo Z-17?",repo,q_emb=[1])
    docs.search_similar.assert_awaited_once_with("shop",[1],9,exact_codes=["Z-17"])
    assert bool(result) == (kind=="exact")
    repo.search_similar.assert_not_called()


@pytest.mark.asyncio
async def test_index_preserves_review_state_until_verified_text_replaces_scan(monkeypatch):
    from uuid import uuid4
    from src.core.documenti import indexing
    org, doc = str(uuid4()), str(uuid4())
    repo = AsyncMock()
    repo.doc_repo.begin_index.return_value = dict(status="claimed", document={"id":doc}, token="stub", fence=1)
    repo.doc_repo.publish_index.return_value = {"id":doc}
    monkeypatch.setattr(indexing, "rag_access", AsyncMock(return_value=True))
    monkeypatch.setenv("MELPIS_AI_REL_OCR_LAYOUT","true")
    monkeypatch.setattr(indexing, "extract_local", AsyncMock(return_value=dict(
        page_texts=["First page", "Price 55 EUR"], pages=2, ocr_pages=1, scanned_pages=[2])))
    result = await indexing.index_content(repo, org, "list.pdf", file_content=b"synthetic",
        metadata={"scanned_pages":[], "ocr_review_required":False},
        embedding_fn=lambda chunks, tipo: [[0.0]*384 for _ in chunks])
    assert result["status"] == "indexed"
    meta = repo.doc_repo.publish_index.await_args.args[-1]
    assert meta["scanned_pages"] == [2] and meta["chunk_pages"] == [1,2]
    assert "ocr_review_required" not in meta
    await indexing.index_content(repo, org, "list.pdf", document_id=doc, metadata=meta,
        text="X-1 | Basic | 55 EUR", embedding_fn=lambda chunks, tipo: [[0.0]*384 for _ in chunks])
    replacement = repo.doc_repo.publish_index.await_args.args[-1]
    assert "scanned_pages" not in replacement and replacement["ocr_pages"] == 0
    assert repo.doc_repo.begin_index.await_args.kwargs["document_id"] == doc


@pytest.mark.asyncio
async def test_index_yields_between_batches_and_preserves_vector_order(monkeypatch):
    from uuid import uuid4

    from src.core.documenti import indexing

    org, doc = str(uuid4()), str(uuid4())
    repo = AsyncMock()
    repo.doc_repo.begin_index.return_value = dict(
        status="claimed", document={"id": doc}, token="stub", fence=1,
    )
    repo.doc_repo.publish_index.return_value = {"id": doc}
    chunks = [str(i) for i in range(9)]
    batches = []

    async def encode(texts, *, timeout, organization_id):
        assert organization_id == org
        batches.append(len(texts))
        return [[float(t)] * 384 for t in texts]

    monkeypatch.setattr(indexing, "rag_access", AsyncMock(return_value=True))
    monkeypatch.setattr(indexing, "chunk_testo", lambda text: chunks)
    monkeypatch.setattr(indexing, "embed_local", encode)
    result = await indexing.index_content(repo, org, "listino", text="Listino sintetico")
    assert result["indexed"] == 9
    assert batches == [4, 4, 1]
    repo.doc_repo.publish_index.assert_awaited_once()
    published, vectors = repo.doc_repo.publish_index.await_args.args[4:6]
    assert published == chunks
    assert [v[0] for v in vectors] == list(range(9))
