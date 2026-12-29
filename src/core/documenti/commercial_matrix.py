"""Inactive candidate commercial decimal document limits matrix (#96 / #97 / #101).

CRITICAL INVARIANTS:
- Disabled by default (`MELPIS_COMMERCIAL_DOC_MATRIX_ENABLED` is false/unset).
- Does NOT modify `src/core/documenti/limits.py` (`UPLOAD_BYTES = 20 MiB`) or
  migration `066_document_file_bytes.sql` (`file_bytes BETWEEN 0 AND 20971520`).
- Higher per-file ceilings (25 MB / 50 MB) CANNOT take effect until capacity,
  proxy, worker memory/timeout, and SQL066 migration proofs receive GO.
- Historical simulations only. Runtime budgets, including trial, live in billing.plans.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from src.core.documenti.limits import (
    EXTRACTION_MEMORY_BYTES,
    EXTRACTION_SECONDS,
    INDEX_SECONDS,
    UPLOAD_BYTES,
)

# Current protected DB constraint ceiling in 066_document_file_bytes.sql (20 MiB)
SQL066_MAX_FILE_BYTES = 20_971_520


@dataclass(frozen=True)
class DecimalDocumentQuota:
    plan_slug: str
    display_name: str
    total_bytes: int | None       # Base-10 decimal bytes (MB = 1_000_000, GB = 1_000_000_000)
    per_file_bytes: int | None    # Base-10 decimal bytes
    trial_decided: bool = True


# Decimal (base-10) commercial candidate matrix:
# Essenziale: 100 MB total / 10 MB per file
# Crescita:   1 GB total   / 25 MB per file
# Scala:      5 GB total   / 50 MB per file
# Trial:      TBD (None)
CANDIDATE_DECIMAL_MATRIX: dict[str, DecimalDocumentQuota] = {
    "starter": DecimalDocumentQuota("starter", "Essenziale", 100_000_000, 10_000_000),
    "pro": DecimalDocumentQuota("pro", "Crescita", 1_000_000_000, 25_000_000),
    "business": DecimalDocumentQuota("business", "Scala", 5_000_000_000, 50_000_000),
    "trial": DecimalDocumentQuota("trial", "Trial", None, None, trial_decided=False),
}


def commercial_doc_matrix_enabled() -> bool:
    """Always False by default; requires explicit opt-in after capacity GO."""
    return os.getenv("MELPIS_COMMERCIAL_DOC_MATRIX_ENABLED", "false").strip().lower() in {"1", "true", "yes"}


def evaluate_effective_document_limits(
    plan_slug: str,
    *,
    is_trial: bool = False,
    allow_inactive_preview: bool = False,
) -> dict[str, object]:
    """Compute effective safe limits bounded by current protected technical/DB ceilings."""
    active = commercial_doc_matrix_enabled()
    if not active and not allow_inactive_preview:
        return {
            "matrix_active": False,
            "plan_slug": "trial" if is_trial else plan_slug,
            "configured_total_bytes": None,
            "configured_per_file_bytes": None,
            "effective_per_file_bytes": None,
            "technical_upload_bytes": UPLOAD_BYTES,
            "sql066_max_file_bytes": SQL066_MAX_FILE_BYTES,
            "requires_capacity_go_for_higher_per_file": False,
            "extraction_seconds": EXTRACTION_SECONDS,
            "index_seconds": INDEX_SECONDS,
            "extraction_memory_bytes": EXTRACTION_MEMORY_BYTES,
        }

    key = "trial" if is_trial else plan_slug
    entry = CANDIDATE_DECIMAL_MATRIX.get(key)
    if entry is None or entry.total_bytes is None or entry.per_file_bytes is None:
        return {
            "matrix_active": active,
            "plan_slug": key,
            "configured_total_bytes": None,
            "configured_per_file_bytes": None,
            "effective_per_file_bytes": None,
            "technical_upload_bytes": UPLOAD_BYTES,
            "sql066_max_file_bytes": SQL066_MAX_FILE_BYTES,
            "requires_capacity_go_for_higher_per_file": False,
            "extraction_seconds": EXTRACTION_SECONDS,
            "index_seconds": INDEX_SECONDS,
            "extraction_memory_bytes": EXTRACTION_MEMORY_BYTES,
        }

    protected_ceiling = min(UPLOAD_BYTES, SQL066_MAX_FILE_BYTES)
    effective_per_file = min(entry.per_file_bytes, protected_ceiling)
    return {
        "matrix_active": active,
        "plan_slug": entry.plan_slug,
        "display_name": entry.display_name,
        "configured_total_bytes": entry.total_bytes,
        "configured_per_file_bytes": entry.per_file_bytes,
        "effective_per_file_bytes": effective_per_file,
        "technical_upload_bytes": UPLOAD_BYTES,
        "sql066_max_file_bytes": SQL066_MAX_FILE_BYTES,
        "requires_capacity_go_for_higher_per_file": entry.per_file_bytes > protected_ceiling,
        "extraction_seconds": EXTRACTION_SECONDS,
        "index_seconds": INDEX_SECONDS,
        "extraction_memory_bytes": EXTRACTION_MEMORY_BYTES,
    }
