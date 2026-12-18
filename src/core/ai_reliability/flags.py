"""Centralized default-off feature flags for Phase A AI Reliability experiments (A-F).

Every flag defaults strictly to False / "legacy" so existing production paths,
public API contracts, and schemas remain 100% unchanged unless explicitly enabled
in an isolated test or future authorized rollout.
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ReliabilityConfig:
    # Exp A: Cache strategy ("legacy" | "off" | "evidence_only" | "exact_versioned_faq")
    cache_mode: str = "legacy"
    # Exp B: Lightweight fact & authority contract + multi-turn context/entity resolution
    fact_contract_enabled: bool = False
    # Exp C: Token-budget adaptive chunking (real 128-token budget + table header preservation)
    adaptive_chunking_enabled: bool = False
    # Exp C2: Layout-aware OCR table row reconstruction
    ocr_layout_grouping_enabled: bool = False
    # Exp D: Hybrid retrieval ("vector_only" | "exact_cosine" | "hybrid_rrf") + candidate_k
    retrieval_mode: str = "vector_only"
    retrieval_candidate_k: int = 3
    retrieval_prompt_k: int = 3
    # Exp E: MiniLM prefix ablation (True = current "query: "/"passage: ", False = no prefix)
    embedding_use_prefixes: bool = True
    # Exp E2: Local lexical-overlap + identity reranker over top-k candidates
    local_reranker_enabled: bool = False
    # Exp F: Structured untrusted prompt envelope + deterministic critical-fact composer + v2 guardrails
    guardrails_v2_enabled: bool = False
    deterministic_critical_composer_enabled: bool = False
    # Exp F2: Multilingual intent + word-boundary opt-out + recent DESC history + tz dates
    multilingual_intent_and_tz_enabled: bool = False
    # Optional config label for manifests/traces
    label: str = "baseline"
    strip_extract_env: bool = False


def config_from_env() -> ReliabilityConfig:
    return ReliabilityConfig(
        cache_mode=os.getenv("MELPIS_AI_REL_CACHE_MODE", "legacy").strip().lower(),
        fact_contract_enabled=_env_bool("MELPIS_AI_REL_FACT_CONTRACT", False),
        adaptive_chunking_enabled=_env_bool("MELPIS_AI_REL_ADAPTIVE_CHUNKING", False),
        ocr_layout_grouping_enabled=_env_bool("MELPIS_AI_REL_OCR_LAYOUT", False),
        retrieval_mode=os.getenv("MELPIS_AI_REL_RETRIEVAL_MODE", "vector_only").strip().lower(),
        retrieval_candidate_k=int(os.getenv("MELPIS_AI_REL_CANDIDATE_K", "3")),
        retrieval_prompt_k=int(os.getenv("MELPIS_AI_REL_PROMPT_K", "3")),
        embedding_use_prefixes=_env_bool("MELPIS_AI_REL_EMBED_PREFIXES", True),
        local_reranker_enabled=_env_bool("MELPIS_AI_REL_LOCAL_RERANKER", False),
        guardrails_v2_enabled=_env_bool("MELPIS_AI_REL_GUARDRAILS_V2", False),
        deterministic_critical_composer_enabled=_env_bool("MELPIS_AI_REL_DET_COMPOSER", False),
        multilingual_intent_and_tz_enabled=_env_bool("MELPIS_AI_REL_MULTILINGUAL_TZ", False),
        strip_extract_env=_env_bool("MELPIS_AI_REL_STRIP_EXTRACT_ENV", False),
        label=os.getenv("MELPIS_AI_REL_LABEL", "env"),
    )
