"""Project synthetic business evidence into indexable text, without answer keys."""
from datetime import date
import re


def exception_documents(exceptions):
    """Preserve distinct windows and conditions. Never turn a slot into opening hours."""
    for i, item in enumerate(exceptions):
        day = date.fromisoformat(item["date"]).isoformat()
        window = item.get("window") or ""
        if item.get("closed") is True or item.get("status") == "closed":
            if window or item.get("open"):
                raise ValueError("Conflicting opening hours")
            value = "chiuso"
        else:
            if not window and item.get("open") and item.get("close"):
                window = f"{item['open']}-{item['close']}"
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d", window):
                raise ValueError("Missing or invalid opening window")
            value = f"aperto {window}"
        reason = item.get("reason")
        if reason:
            value += f" per {reason}"
        yield f"Orari {day} {i}", [f"Eccezione straordinaria {day}: {value}."]


def document_chunks(pages):
    """Use production page boundaries, preserving commercial headings within each page."""
    from src.core.documenti.chunking import chunk_testo
    return [chunk for page in pages for chunk in chunk_testo(page)]


def development_documents(tenant):
    yield from exception_documents(tenant.hours_exceptions)
    for doc in tenant.documents:
        if doc.organization_id != tenant.organization_id:
            raise ValueError("Cross-tenant document")
        if doc.is_active and doc.index_verified and not doc.ocr_review_required:
            yield doc.name, document_chunks([doc.content])
