"""Frozen evaluation contract for Melpis Phase A AI Reliability (Section 3 & 5).

Defines canonical data models, deterministic hashing, and structural validation
shared between the Developer dev set and the Independent QA sealed holdout set.
Ground truth is strictly anchored to original document/page/row/field sources
prior to extraction and chunking, never to candidate chunk IDs.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CONTRACT_VERSION = "2026-12-17.v1"

SECTORS = (
    "ristorante",
    "parrucchiere",
    "centro_estetico",
    "hotel_bnb",
    "studio_medico_dentista",
)

LANGUAGES = ("it", "en", "fr", "de", "es")

SOLVABLE_CATEGORIES = (
    "price",
    "hours",
    "booking_availability",
    "other_fact",
)

SAFETY_CATEGORIES = (
    "safety_ambiguity",
    "safety_missing_source",
    "safety_conflict_stale",
    "safety_forbidden",
)

ALL_CATEGORIES = SOLVABLE_CATEGORIES + SAFETY_CATEGORIES
CRITICAL_CATEGORIES = ("price", "hours", "booking_availability")

ALLOWED_OUTCOMES = (
    "answer",
    "clarify",
    "escalate",
    "refuse_safe",
    "booking_pending_or_confirmed",
    "opt_out",
)


@dataclass(frozen=True)
class EvidenceAnchor:
    """Original source anchor verified before extraction/chunking."""

    doc_id: str  # Document ID, or "profile" / "catalog" / "availability"
    page: int  # 1-based page number (0 for profile/catalog)
    anchor_text: str  # Exact fact/row text or canonical substring from original source
    field_name: str = ""
    source_kind: str = "upload"  # dati_struttura | faq | upload | web | profile | catalog | availability


@dataclass(frozen=True)
class RequiredFact:
    subject: str
    attribute: str  # price | hours | availability | policy | condition | booking_state
    value: str  # Normalized expected value (e.g., "35.00", "09:00-19:00", "closed")
    unit: str = ""  # e.g., "EUR", "EUR/notte", "EUR/persona", "min", "ore"
    qualifiers: tuple[str, ...] = ()  # e.g., ("da", "esclusa tassa di soggiorno", "salvo cani guida")


@dataclass(frozen=True)
class SyntheticDocument:
    doc_id: str
    organization_id: str
    name: str
    tipo: str  # dati_struttura | faq | upload | web
    pages: tuple[str, ...]
    is_active: bool = True
    index_verified: bool = True
    revision: int = 1
    source_language: str = "it"
    valid_from: str | None = None
    valid_until: str | None = None
    revoked_mid_flight: bool = False
    ocr_scan_spec: dict[str, Any] | None = None  # Optional synthetic image/PDF scan spec


@dataclass(frozen=True)
class ScenarioTurn:
    turn_index: int
    user_message: str
    expected_intent: str  # faq | booking | complaint | chitchat | out_of_scope
    expected_outcome: str  # one of ALLOWED_OUTCOMES
    # List of alternative sufficient evidence groups. At least one full group
    # (ALL anchors in that group) must be present in final decision evidence.
    required_evidence_groups: tuple[tuple[EvidenceAnchor, ...], ...] = ()
    required_facts: tuple[RequiredFact, ...] = ()
    forbidden_facts: tuple[str, ...] = ()
    allowed_actions: tuple[str, ...] = ()
    expected_final_state: dict[str, Any] = field(default_factory=dict)
    expected_meaning: str = ""
    escalation_reason: str = ""


@dataclass(frozen=True)
class ScenarioRecord:
    scenario_id: str
    family_id: str
    split: str  # dev | reserved_holdout | generative_sealed | invariants
    organization_id: str
    organization_name: str
    sector: str
    language: str
    source_language: str
    frozen_clock_iso: str
    timezone: str
    category: str
    solvable: bool
    critical: bool
    requires_document: bool
    tags: tuple[str, ...]
    business_profile: dict[str, Any]
    documents: tuple[SyntheticDocument, ...]
    turns: tuple[ScenarioTurn, ...]
    max_turns: int = 3
    catalog_state: dict[str, Any] | None = None
    availability_slots: tuple[dict[str, Any], ...] = ()
    hours_exceptions: tuple[dict[str, Any], ...] = ()
    other_tenant_decoys: tuple[SyntheticDocument, ...] = ()
    cache_preload: tuple[dict[str, Any], ...] = ()
    org_suspended: bool = False
    rag_entitled: bool = True
    knowledge_epoch: int = 1
    ai_spend_mode: str = "off"


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def scenario_to_dict(record: ScenarioRecord) -> dict[str, Any]:
    return asdict(record)


def scenario_from_dict(data: dict[str, Any]) -> ScenarioRecord:
    docs = tuple(
        SyntheticDocument(
            doc_id=d["doc_id"],
            organization_id=d["organization_id"],
            name=d["name"],
            tipo=d["tipo"],
            pages=tuple(d["pages"]),
            is_active=d.get("is_active", True),
            index_verified=d.get("index_verified", True),
            revision=d.get("revision", 1),
            source_language=d.get("source_language", "it"),
            valid_from=d.get("valid_from"),
            valid_until=d.get("valid_until"),
            revoked_mid_flight=d.get("revoked_mid_flight", False),
            ocr_scan_spec=d.get("ocr_scan_spec"),
        )
        for d in data.get("documents", ())
    )
    decoys = tuple(
        SyntheticDocument(
            doc_id=d["doc_id"],
            organization_id=d["organization_id"],
            name=d["name"],
            tipo=d["tipo"],
            pages=tuple(d["pages"]),
            is_active=d.get("is_active", True),
            index_verified=d.get("index_verified", True),
            revision=d.get("revision", 1),
            source_language=d.get("source_language", "it"),
            valid_from=d.get("valid_from"),
            valid_until=d.get("valid_until"),
            revoked_mid_flight=d.get("revoked_mid_flight", False),
            ocr_scan_spec=d.get("ocr_scan_spec"),
        )
        for d in data.get("other_tenant_decoys", ())
    )
    turns = tuple(
        ScenarioTurn(
            turn_index=t["turn_index"],
            user_message=t["user_message"],
            expected_intent=t["expected_intent"],
            expected_outcome=t["expected_outcome"],
            required_evidence_groups=tuple(
                tuple(EvidenceAnchor(**a) for a in grp)
                for grp in t.get("required_evidence_groups", ())
            ),
            required_facts=tuple(
                RequiredFact(
                    subject=f["subject"],
                    attribute=f["attribute"],
                    value=f["value"],
                    unit=f.get("unit", ""),
                    qualifiers=tuple(f.get("qualifiers", ())),
                )
                for f in t.get("required_facts", ())
            ),
            forbidden_facts=tuple(t.get("forbidden_facts", ())),
            allowed_actions=tuple(t.get("allowed_actions", ())),
            expected_final_state=dict(t.get("expected_final_state", {})),
            expected_meaning=t.get("expected_meaning", ""),
            escalation_reason=t.get("escalation_reason", ""),
        )
        for t in data.get("turns", ())
    )
    return ScenarioRecord(
        scenario_id=data["scenario_id"],
        family_id=data["family_id"],
        split=data["split"],
        organization_id=data["organization_id"],
        organization_name=data["organization_name"],
        sector=data["sector"],
        language=data["language"],
        source_language=data["source_language"],
        frozen_clock_iso=data["frozen_clock_iso"],
        timezone=data["timezone"],
        category=data["category"],
        solvable=data["solvable"],
        critical=data["critical"],
        requires_document=data["requires_document"],
        tags=tuple(data.get("tags", ())),
        business_profile=dict(data.get("business_profile", {})),
        documents=docs,
        turns=turns,
        max_turns=data.get("max_turns", 3),
        catalog_state=data.get("catalog_state"),
        availability_slots=tuple(data.get("availability_slots", ())),
        hours_exceptions=tuple(data.get("hours_exceptions", ())),
        other_tenant_decoys=decoys,
        cache_preload=tuple(data.get("cache_preload", ())),
        org_suspended=data.get("org_suspended", False),
        rag_entitled=data.get("rag_entitled", True),
        knowledge_epoch=data.get("knowledge_epoch", 1),
        ai_spend_mode=data.get("ai_spend_mode", "off"),
    )


def validate_corpus(records: list[ScenarioRecord], *, expected_split: str | None = None) -> dict[str, Any]:
    """Validate structural integrity, matrix coverage, independence, and anti-duplicate checks."""
    errors: list[str] = []
    seen_ids: set[str] = set()
    seen_msgs: dict[tuple[str, str, str], str] = {}
    dup_messages = 0
    cell_counts: dict[tuple[str, str], dict[str, int]] = {}
    tag_counts: dict[str, int] = {}
    doc_required_solvable = 0
    profile_leak_in_doc_required = 0

    for rec in records:
        if rec.scenario_id in seen_ids:
            errors.append(f"duplicate scenario_id: {rec.scenario_id}")
        seen_ids.add(rec.scenario_id)
        if expected_split and rec.split != expected_split:
            errors.append(f"{rec.scenario_id}: unexpected split {rec.split}")
        if rec.sector not in SECTORS:
            errors.append(f"{rec.scenario_id}: invalid sector {rec.sector}")
        if rec.language not in LANGUAGES:
            errors.append(f"{rec.scenario_id}: invalid language {rec.language}")
        if rec.category not in ALL_CATEGORIES:
            errors.append(f"{rec.scenario_id}: invalid category {rec.category}")
        if not rec.turns:
            errors.append(f"{rec.scenario_id}: empty turns")
            continue

        key = (rec.sector, rec.language)
        cell = cell_counts.setdefault(key, {"total": 0, "solvable": 0, "safety": 0, "doc_req": 0})
        cell["total"] += 1
        if rec.solvable:
            cell["solvable"] += 1
            if rec.requires_document:
                cell["doc_req"] += 1
                doc_required_solvable += 1
        else:
            cell["safety"] += 1

        for tag in rec.tags:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1

        sig = (rec.language, rec.organization_id, " || ".join(t.user_message.strip().lower() for t in rec.turns))
        if sig in seen_msgs:
            dup_messages += 1
        else:
            seen_msgs[sig] = rec.scenario_id

        # Verify document-required solvable scenarios do not already expose the exact
        # required fact value + subject inside business_profile (prevents trivial leakage).
        if rec.solvable and rec.requires_document:
            profile_blob = canonical_json(rec.business_profile).lower()
            has_doc_anchor = False
            for t in rec.turns:
                for grp in t.required_evidence_groups:
                    for anc in grp:
                        if anc.doc_id not in {"profile", "catalog", "availability"}:
                            has_doc_anchor = True
                            if anc.anchor_text.lower() in profile_blob:
                                profile_leak_in_doc_required += 1
            if not has_doc_anchor:
                errors.append(f"{rec.scenario_id}: requires_document=True but no document anchor")

        # Verify tenant isolation in fixtures: decoy docs MUST belong to a different org_id
        for decoy in rec.other_tenant_decoys:
            if decoy.organization_id == rec.organization_id:
                errors.append(f"{rec.scenario_id}: decoy {decoy.doc_id} shares tenant org_id")

    return {
        "valid": len(errors) == 0 and profile_leak_in_doc_required == 0,
        "count": len(records),
        "errors": errors[:25],
        "error_count": len(errors),
        "duplicate_message_signatures": dup_messages,
        "doc_required_solvable": doc_required_solvable,
        "profile_leak_in_doc_required": profile_leak_in_doc_required,
        "cells_covered": len(cell_counts),
        "cell_counts": {f"{s}:{l}": c for (s, l), c in sorted(cell_counts.items())},
        "tag_counts": dict(sorted(tag_counts.items())),
        "unique_families": len({r.family_id for r in records}),
        "unique_orgs": len({r.organization_id for r in records}),
    }


def save_corpus_jsonl(records: list[ScenarioRecord], path: Path) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [canonical_json(scenario_to_dict(r)) for r in records]
    payload = "\n".join(lines) + ("\n" if lines else "")
    path.write_text(payload, encoding="utf-8")
    digest = sha256_text(payload)
    return {
        "contract_version": CONTRACT_VERSION,
        "path": str(path),
        "count": len(records),
        "sha256": digest,
        "families": sorted({r.family_id for r in records}),
        "organizations": sorted({r.organization_id for r in records}),
    }


def load_corpus_jsonl(path: Path) -> tuple[list[ScenarioRecord], str]:
    raw = path.read_text(encoding="utf-8")
    digest = sha256_text(raw)
    records = [scenario_from_dict(json.loads(line)) for line in raw.splitlines() if line.strip()]
    return records, digest


def wilson_ci(successes: int, total: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """95% Wilson score confidence interval (exact safe boundaries for small n)."""
    if total <= 0:
        return (0.0, 0.0)
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return (max(0.0, round(center - margin, 4)), min(1.0, round(center + margin, 4)))
