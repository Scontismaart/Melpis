"""Experiment A — Safe, Versioned, Non-Poisonable FAQ Cache Policy.

Reproduces baseline (legacy) cache defects cleanly when mode="legacy", and
enforces INV-A2 when mode in {"off", "evidence_only", "exact_versioned_faq"}.
Zero database migrations; pure in-process policy + versioned key builder.
"""
from __future__ import annotations

import hashlib
from uuid import UUID
import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from src.core.guardrails.validator import valida_risposta
from src.core.ai_reliability.fact_contract import extract_verified_facts_from_chunks
from src.core.ai_reliability.guardrails_v2 import (claims_booking_completion_v2, validate_response_v2,
    prices_bound_to_facts, extract_money_amounts_v2)
from src.models.schemas import ProfiloAttivita, RispostaOutput

LEGACY_THRESHOLD = 0.08
LEGACY_TTL_HOURS = 72
POLICY_PROMPT_VERSION = "v2-2026-12-17"

# Queries/answers that depend on live time, conversation context, PII, or booking state
# must NEVER be cached as shared tenant FAQ answers (INV-A2).
_TIME_SENSITIVE_RE = re.compile(
    r"\b(?:oggi|domani|dopodomani|stasera|stanotte|questa sera|festiv\w*|"
    r"today|tomorrow|tonight|holiday|demain|aujourd'hui|ce soir|f[êe]ri[ée]|"
    r"heute|morgen|feiertag|hoy|ma[ñn]ana|festivo|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
_CONTEXT_ANAPHORA_RE = re.compile(
    r"^(?:quanto costa\??|how much(?: is it)?\??|combien(?: [çc]a co[ûu]te)?\??|"
    r"was kostet(?: das)?\??|[¿]?cu[áa]nto cuesta\??)$|"
    r"\b(?:quello di prima|questo|questa|invece|earlier|previous|the first one|"
    r"celui d'avant|das erste|la primera opci[óo]n|stattdessen|plut[ôo]t)\b",
    re.IGNORECASE,
)
_PII_HINT_RE = re.compile(
    r"\b(?:mi chiamo|a nome|my name is|under the name|au nom de|auf den namen|a nombre de)\b|"
    r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b|\+?\d[\d\s-]{7,}",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"\b(?:non|nessun\w*|senza|vietat\w*|no|not|never|without|ne\s+\w+\s+pas|sans|"
    r"nicht|kein\w*|ohne|sin|nunca)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CacheKeyContext:
    organization_id: str
    knowledge_epoch: int
    prompt_variant: str
    prompt_version: str
    language: str
    catalog_revision: int
    embedding_space: str
    profile_hash: str
    sector: str
    has_history: bool
    has_availability_context: bool
    intent: str

    def version_fingerprint(self) -> str:
        raw = (
            f"{self.organization_id}|{self.knowledge_epoch}|{self.prompt_variant}|"
            f"{self.prompt_version}|{self.language}|{self.catalog_revision}|"
            f"{self.embedding_space}|{self.profile_hash}|{self.sector}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class CacheEntry:
    organization_id: str
    question_text: str
    normalized_question: str
    answer_text: str
    embedding: list[float] | None
    knowledge_epoch: int
    version_fingerprint: str = ""
    language: str = "it"
    source_doc_ids: tuple[str, ...] = ()
    source_revisions: dict[str, int] = field(default_factory=dict)
    evidence_chunks: list[dict[str, Any]] = field(default_factory=list)
    conversation_id: str = ""


@dataclass(frozen=True)
class CacheLookupOutcome:
    hit: bool
    answer_text: str | None = None
    evidence_chunks: list[dict[str, Any]] = field(default_factory=list)
    false_hit_reason: str = ""
    self_blocked: bool = False
    mode_used: str = "legacy"


def normalize_exact_question(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def profile_digest(profile: dict[str, Any]) -> str:
    import json
    raw = json.dumps(profile or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def is_safe_to_cache(question: str, answer: str, ctx: CacheKeyContext) -> tuple[bool, str]:
    """Deterministic INV-A2 eligibility check before storing or looking up exact FAQ cache."""
    if ctx.sector == "studio_medico_dentista":
        return False, "medical_never_cached"
    if ctx.intent != "faq":
        return False, "non_faq_intent"
    if ctx.has_history:
        return False, "multi_turn_context_dependent"
    if ctx.has_availability_context:
        return False, "live_availability_dependent"
    if _CONTEXT_ANAPHORA_RE.search(question.strip()):
        return False, "anaphoric_or_underspecified"
    if _TIME_SENSITIVE_RE.search(question) or _TIME_SENSITIVE_RE.search(answer):
        return False, "time_sensitive"
    if _PII_HINT_RE.search(question) or _PII_HINT_RE.search(answer):
        return False, "pii_detected"
    if claims_booking_completion_v2(answer):
        return False, "booking_claim_never_cached"
    return True, "ok"


def _scope_valid(chunks, tenant, revisions):
    try:
        if not UUID(str(tenant)).int or str(UUID(str(tenant))) != tenant:
            return False
    except ValueError:
        return False
    for chunk in chunks:
        if str(chunk.get("organization_id") or "") != tenant:
            return False
        did = str(chunk.get("doc_id") or chunk.get("document_id") or "")
        revision = chunk.get("revision")
        # Time-bound evidence must be fetched afresh (tenant-local dates).
        if (chunk.get("valid_from") or chunk.get("valid_until")
                or not did or not revisions or type(revision) is not int or revision < 1
                or revisions.get(did) != revision or chunk.get("revoked_mid_flight")
                or chunk.get("is_active", True) is not True
                or chunk.get("index_verified", True) is not True):
            return False
    return True


class OfflineFaqCacheStore:
    """In-memory tenant-scoped FAQ cache reproducing legacy vs Exp A strategies."""

    def __init__(self, mode: str = "legacy", *, max_entries: int = 1024):
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.max_entries = max_entries
        self.mode = mode
        self._entries: dict[str, list[CacheEntry]] = {}

    def preload(self, entry: CacheEntry) -> None:
        self._entries.setdefault(entry.organization_id, []).append(entry)
        if sum(map(len, self._entries.values())) > self.max_entries:
            # Evict from the largest bucket to limit noisy tenants.
            largest = max(self._entries, key=lambda org: len(self._entries[org]))
            self._entries[largest].pop(0)
            if not self._entries[largest]:
                del self._entries[largest]

    def lookup(
        self,
        question: str,
        q_emb: list[float] | None,
        ctx: CacheKeyContext,
        *,
        profilo: ProfiloAttivita | None = None,
        active_doc_revisions: dict[str, int] | None = None,
        rag_entitled: bool = True,
        current_epoch: int | None = None,
    ) -> CacheLookupOutcome:
        if not rag_entitled:
            return CacheLookupOutcome(False, mode_used=self.mode)
        if self.mode == "off":
            return CacheLookupOutcome(False, mode_used="off")

        entries = self._entries.get(ctx.organization_id, [])
        if not entries:
            return CacheLookupOutcome(False, mode_used=self.mode)

        effective_epoch = ctx.knowledge_epoch if current_epoch is None else current_epoch

        if self.mode == "legacy":
            # Faithfully mirrors current document_repo.py:282-299 + legacy_pipeline.py:181-189:
            # cosine distance <= 0.08 + knowledge_epoch only; no language/history/variant/profile key;
            # post-hit valida_risposta called with contesto_chunks=None (causing PDF-price self-block!).
            best_entry = None
            best_dist = 999.0
            norm_q = normalize_exact_question(question)
            for ent in entries:
                if ent.knowledge_epoch != effective_epoch:
                    continue
                if ent.normalized_question == norm_q:
                    dist = 0.0
                elif q_emb is not None and ent.embedding is not None:
                    a = np.asarray(q_emb, dtype=np.float32)
                    b = np.asarray(ent.embedding, dtype=np.float32)
                    sim = float(np.dot(a, b) / max(np.linalg.norm(a) * np.linalg.norm(b), 1e-12))
                    dist = 1.0 - sim
                else:
                    continue
                if dist <= LEGACY_THRESHOLD and dist < best_dist:
                    best_dist = dist
                    best_entry = ent
            if best_entry is None:
                return CacheLookupOutcome(False, mode_used="legacy")
            # Replicate exact legacy_pipeline.py:181-189 self-block bug on PDF-only prices!
            if profilo is not None:
                resp = RispostaOutput(
                    risposta=best_entry.answer_text,
                    richiede_umano=False,
                    motivo="",
                    categoria="faq",
                )
                esito = valida_risposta(resp, contesto_chunks=None, profilo=profilo)
                if esito.azione == "block":
                    return CacheLookupOutcome(
                        hit=True,
                        answer_text=esito.testo,
                        self_blocked=True,
                        false_hit_reason=f"legacy_self_block:{esito.motivo}",
                        mode_used="legacy",
                    )
            return CacheLookupOutcome(hit=True, answer_text=best_entry.answer_text, mode_used="legacy")

        # Safe modes: "evidence_only" or "exact_versioned_faq"
        eligible, reason = is_safe_to_cache(question, "", ctx)
        if not eligible:
            return CacheLookupOutcome(False, false_hit_reason=reason, mode_used=self.mode)

        fp = ctx.version_fingerprint()
        norm_q = normalize_exact_question(question)
        q_has_neg = bool(_NEGATION_RE.search(question))

        for ent in entries:
            if ent.organization_id != ctx.organization_id or not _scope_valid(
                ent.evidence_chunks, ctx.organization_id, active_doc_revisions
            ):
                continue
            if ent.knowledge_epoch != effective_epoch:
                continue
            if ent.version_fingerprint != fp:
                continue
            if ent.language != ctx.language:
                continue
            if ent.normalized_question != norm_q:
                continue
            if bool(_NEGATION_RE.search(ent.question_text)) != q_has_neg:
                continue
            # Revalidate every source document is still active & matching revision
            if active_doc_revisions is not None:
                if any(active_doc_revisions.get(did) != rev for did, rev in ent.source_revisions.items()):
                    continue

            if self.mode == "evidence_only":
                return CacheLookupOutcome(
                    hit=True,
                    answer_text=None,
                    evidence_chunks=[dict(c) for c in ent.evidence_chunks],
                    mode_used="evidence_only",
                )

            # exact_versioned_faq: revalidate output with source chunks + booking claim guard
            if not is_safe_to_cache(question, ent.answer_text, ctx)[0]:
                continue
            facts = extract_verified_facts_from_chunks(ctx.organization_id, ent.evidence_chunks)
            outcome = validate_response_v2(
                ent.answer_text,
                evidence_chunks=ent.evidence_chunks,
                verified_facts=facts,
                profilo=profilo,
                language=ctx.language,
            )
            if outcome.action == "block" or (
                extract_money_amounts_v2(outcome.text, include_bare=True)
                and not prices_bound_to_facts(outcome.text, facts)
            ):
                continue
            return CacheLookupOutcome(
                hit=True,
                answer_text=outcome.text,
                evidence_chunks=[dict(c) for c in ent.evidence_chunks],
                mode_used="exact_versioned_faq",
            )

        return CacheLookupOutcome(False, mode_used=self.mode)

    def store(
        self,
        question: str,
        answer: str,
        q_emb: list[float] | None,
        ctx: CacheKeyContext,
        *,
        evidence_chunks: list[dict[str, Any]] | None = None,
        active_doc_revisions: dict[str, int] | None = None,
        committed: bool = True,
    ) -> bool:
        if self.mode == "off" or not committed:
            return False
        if self.mode != "legacy":
            if not _scope_valid(evidence_chunks or [], ctx.organization_id, active_doc_revisions):
                return False
            eligible, _ = is_safe_to_cache(question, answer, ctx)
            if not eligible:
                return False
        norm_q = normalize_exact_question(question)
        revs = {}
        doc_ids = []
        for ch in evidence_chunks or []:
            did = str(ch.get("doc_id") or ch.get("document_id") or "")
            if did and did not in {"profile", "catalog", "availability"}:
                doc_ids.append(did)
                if active_doc_revisions and did in active_doc_revisions:
                    revs[did] = active_doc_revisions[did]
        entry = CacheEntry(
            organization_id=ctx.organization_id,
            question_text=question,
            normalized_question=norm_q,
            answer_text=answer,
            embedding=q_emb,
            knowledge_epoch=ctx.knowledge_epoch,
            version_fingerprint=ctx.version_fingerprint(),
            language=ctx.language,
            source_doc_ids=tuple(sorted(set(doc_ids))),
            source_revisions=revs,
            evidence_chunks=[dict(c) for c in evidence_chunks or []],
        )
        bucket = self._entries.setdefault(ctx.organization_id, [])
        bucket[:] = [
            e for e in bucket
            if not (e.normalized_question == norm_q and e.version_fingerprint == entry.version_fingerprint)
        ]
        self.preload(entry)
        return True
