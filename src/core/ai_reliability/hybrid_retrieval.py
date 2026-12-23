"""Experiment D & E — Tenant-Scoped Hybrid Retrieval (Exact Code + Lexical + Semantic RRF).

Strict INV-A1 enforcement:
- Every candidate leg filters organization_id == org_id, is_active=True,
  index_verified=True, and not revoked_mid_flight BEFORE any scoring or LIMIT.
- Zero cross-tenant IDF/BM25 corpus statistics: lexical statistics are computed
  strictly over the requesting tenant's active verified chunks only!
- Protects significant punctuation in service codes (1-2, 1-20, 01-2, A0 vs AO, M-14).
- Generates exact-code candidates independently of vector top-3.
- Supports multi-subquestion coverage selection within a fixed prompt budget.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from src.core.documenti.priorita import get_priorita_num

# Match explicit alphanumeric/hyphen service codes like 1-2, 1-20, 01-2, A0, AO, XB0001, B-14, D-01, X-10, R-55, M-104
_CODE_PATTERN = re.compile(
    r"(?<![\w-])("
    r"\d{1,3}-\d{1,4}"  # 1-2, 1-20, 01-2, 99-99
    r"|[A-Za-z]{1,3}-\d{1,4}"  # D-01, M-14, X-10, R-55
    r"|[A-Za-z]{1,3}\d{1,4}"  # A0, A9, K0, XB0001
    r"|\bAO\b|\bKO\b"  # Confusable alpha twin codes (AO vs A0, KO vs K0)
    r")(?![\w-])"
)
_RANGE_CONTEXT_AFTER_RE = re.compile(
    r"^\s*(?:person\w*|people|guests?|ospit\w*|copert\w*|min(?:ut\w*)?|ore|hours?|heures?|stunden|horas?|"
    r"giorn\w*|days?|jours?|tage\w*|d[íi]as?|nott\w*|nights?|nuits?|n[äa]cht\w*|noches?|"
    r"ann\w*|years?|ans|jahre\w*|a[ñn]os?|euro|eur|€|tavol\w*|sedut\w*)\b",
    re.IGNORECASE,
)
_HOURS_CONTEXT_BEFORE_RE = re.compile(
    r"(?:orari\w*|apert\w*|chiud\w*|dalle|hours?|open\w*|from|horaires?|ouvert\w*|de|[öo]ffnungszeiten|von|horario\w*|abierto\w*)\s*:?\s*$",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[\w'-]{2,}", re.UNICODE)

# Minimal stopword list across IT/EN/FR/DE/ES for lexical scoring
_STOPWORDS = frozenset({
    "il", "lo", "la", "le", "gli", "un", "una", "di", "da", "in", "con", "su", "per", "tra", "fra",
    "che", "chi", "del", "della", "delle", "dei", "degli", "nel", "nella", "al", "alla", "alle",
    "mi", "ti", "si", "ci", "vi", "sono", "siete", "avete", "fate", "e", "o", "ma", "se",
    "the", "and", "for", "are", "you", "your", "what", "how", "much", "is", "it", "can", "do", "to", "in", "on", "of", "a", "an",
    "le", "la", "les", "des", "du", "de", "un", "une", "est", "sont", "vous", "avez", "quel", "quelle", "pour", "et", "ou", "au", "aux",
    "der", "die", "das", "den", "dem", "ein", "eine", "ist", "sind", "sie", "haben", "was", "wie", "viel", "für", "fur", "und", "oder", "im", "am",
    "el", "la", "los", "las", "de", "del", "un", "una", "es", "son", "para", "por", "con", "que", "cual", "cuál", "cuanto", "cuánto", "hay", "en",
})

# Cross-lingual domain anchor dictionary (zero LLM, pure domain vocabulary bridge!)
_CROSS_LINGUAL_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "parking": ("parcheggio", "posto auto", "garage"),
    "parkplatz": ("parcheggio", "posto auto", "garage"),
    "parkplätze": ("parcheggio", "posto auto", "garage"),
    "aparcamiento": ("parcheggio", "posto auto", "garage"),
    "cancel": ("disdire", "disdetta", "annullare", "cancellazione", "cancellazioni", "preavviso"),
    "cancellation": ("disdire", "disdetta", "annullare", "cancellazione", "cancellazioni", "preavviso"),
    "annuler": ("disdire", "disdetta", "annullare", "cancellazione", "preavviso"),
    "annulation": ("disdire", "disdetta", "annullare", "cancellazione", "preavviso"),
    "stornierung": ("disdire", "disdetta", "annullare", "cancellazione", "preavviso"),
    "stornierungsfrist": ("disdire", "disdetta", "annullare", "cancellazione", "preavviso"),
    "cancelar": ("disdire", "disdetta", "annullare", "cancellazione", "preavviso"),
    "pets": ("animali", "cane", "cani", "guida"),
    "dogs": ("animali", "cane", "cani", "guida"),
    "animaux": ("animali", "cane", "cani", "guida"),
    "chiens": ("animali", "cane", "cani", "guida"),
    "hunde": ("animali", "cane", "cani", "guida"),
    "haustiere": ("animali", "cane", "cani", "guida"),
    "mascotas": ("animali", "cane", "cani", "guida"),
    "perro": ("animali", "cane", "cani", "guida"),
    "home": ("domicilio",),
    "domicile": ("domicilio",),
    "hausbesuche": ("domicilio",),
    "hausbesuch": ("domicilio",),
    "saturday": ("sabato", "chiusura", "ultimo ingresso"),
    "saturdays": ("sabato", "chiusura", "ultimo ingresso"),
    "samedi": ("sabato", "chiusura", "ultimo ingresso"),
    "samstag": ("sabato", "chiusura", "ultimo ingresso"),
    "samstags": ("sabato", "chiusura", "ultimo ingresso"),
    "sábado": ("sabato", "chiusura", "ultimo ingresso"),
    "sabado": ("sabato", "chiusura", "ultimo ingresso"),
    "sábados": ("sabato", "chiusura", "ultimo ingresso"),
    "holiday": ("eccezione", "straordinaria", "chiuso", "festiv"),
    "férié": ("eccezione", "straordinaria", "chiuso", "festiv"),
    "ferie": ("eccezione", "straordinaria", "chiuso", "festiv"),
    "sonderzeiten": ("eccezione", "straordinaria", "chiuso", "festiv"),
    "festivo": ("eccezione", "straordinaria", "chiuso", "festiv"),
    "open": ("aperti", "orari", "chiusura", "eccezione"),
    "close": ("chiusura", "chiudete", "ultimo ingresso"),
    "admission": ("ultimo ingresso", "check-in", "segreteria"),
    "entrée": ("ultimo ingresso", "check-in", "segreteria"),
    "einlass": ("ultimo ingresso", "check-in", "segreteria"),
    "entrada": ("ultimo ingresso", "check-in", "segreteria"),
}


@dataclass
class IndexedChunk:
    chunk_id: str
    organization_id: str
    doc_id: str
    document_name: str
    tipo: str  # dati_struttura | faq | upload | web
    page: int
    chunk_index: int
    content: str
    embedding: np.ndarray
    is_active: bool = True
    index_verified: bool = True
    revision: int = 1
    valid_from: str | None = None
    valid_until: str | None = None
    revoked_mid_flight: bool = False


@dataclass
class RetrievalResult:
    candidates_k3: list[dict[str, Any]]
    candidates_k10: list[dict[str, Any]]
    candidates_k20: list[dict[str, Any]]
    selected_for_prompt: list[dict[str, Any]]
    explicit_codes_queried: tuple[str, ...] = ()
    explicit_codes_matched: tuple[str, ...] = ()
    explicit_codes_missing: tuple[str, ...] = ()
    top1_margin: float = 0.0
    abstain_recommended: bool = False
    abstain_reason: str = ""
    mode_used: str = "vector_only"


def extract_explicit_codes(text: str) -> list[str]:
    """Extract service codes while avoiding ISO dates, clock times, hour ranges, and quantity ranges."""
    cleaned = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", text or "")
    cleaned = re.sub(r"\b\d{1,2}:\d{2}\b", " ", cleaned)
    seen: list[str] = []
    for m in _CODE_PATTERN.finditer(cleaned):
        code = m.group(1)
        # Skip numeric ranges followed by quantity/time units (e.g. "2-3 persone", "10-15 min")
        # or 2-digit hour ranges like "09-18" in an hours context.
        if re.fullmatch(r"\d{1,3}-\d{1,4}", code):
            after = cleaned[m.end():m.end() + 24]
            before = cleaned[max(0, m.start() - 32):m.start()]
            if _RANGE_CONTEXT_AFTER_RE.match(after):
                continue
            left_s, right_s = code.split("-", 1)
            if (len(left_s) == 2 and len(right_s) == 2
                    and 0 <= int(left_s) <= 23 and 1 <= int(right_s) <= 24
                    and int(left_s) < int(right_s)
                    and (_HOURS_CONTEXT_BEFORE_RE.search(before) or re.search(r"\b(?:orari\w*|hours?|horaires?|[öo]ffnungszeiten|horario\w*)\b", cleaned, re.I))):
                continue
        if code not in seen:
            seen.append(code)
    return seen


def resolve_tariff_codes(message: str, codes: set[str], subjects: set[str]) -> set[str]:
    """Disambiguate a label descriptor only after exact retrieval, never before.

    Require a single verified SKU and a full contiguous product name. A descriptor
    may move from end to front in translation. Unknown or competing identifiers
    and requests for multiple items must remain visible to the caller.
    """
    if len(codes) != 2:
        return codes
    matches = {s for s in subjects if s.partition("|")[0].strip().casefold() in codes}
    if len(matches) != 1:
        return codes
    sku, _, name = matches.pop().partition("|")
    sku = sku.strip().casefold()
    descriptor, = codes - {sku}
    words = name.casefold().split()
    if (len(words) < 2 or descriptor not in words
            or not re.fullmatch(r"[a-z]{1,3}[0-9]{1,4}", descriptor)):
        return codes
    text = " ".join(message.casefold().split())
    token = r"(?<![\w-])" + re.escape(descriptor) + r"(?![\w-])"
    if len(re.findall(token, text)) != 1:
        return codes
    if re.search(r"\b(?:sku|codice|code|artikelnummer|código)\s*[:#-]?\s*" + token, text):
        return codes
    labels = [" ".join(words)]
    if words[-1] == descriptor:
        labels.append(" ".join([descriptor, *words[:-1]]))
    elif words[0] == descriptor:
        labels.append(" ".join([*words[1:], descriptor]))
    if any(re.search(r"(?<![\w-])" + re.escape(label) + r"(?![\w-])", text) for label in labels):
        return {sku}
    return codes


def _code_matches_chunk(code: str, content: str) -> bool:
    """Exact code match protecting punctuation, leading zeros (01-2 != 1-2), and A0 vs AO."""
    # Case-sensitive exact boundary check first (distinguishes A0 vs AO and exact digits)
    pat = re.compile(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])")
    if pat.search(content):
        return True
    # Case-insensitive fallback ONLY when code does NOT risk 0/O confusion
    if "0" not in code and "O" not in code.upper():
        return re.compile(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", re.IGNORECASE).search(content) is not None
    return False


def _lexical_tokens(text: str, *, expand_cross_lingual: bool = True) -> list[str]:
    base = [w.lower() for w in _WORD_RE.findall(text or "") if w.lower() not in _STOPWORDS]
    if not expand_cross_lingual:
        return base
    expanded = list(base)
    for tok in base:
        for syn in _CROSS_LINGUAL_EXPANSIONS.get(tok, ()):
            for part in syn.split():
                if part not in expanded:
                    expanded.append(part)
    return expanded


def _trigrams(text: str) -> set[str]:
    norm = " " + " ".join((text or "").lower().split()) + " "
    if len(norm) < 3:
        return {norm}
    return {norm[i : i + 3] for i in range(len(norm) - 2)}


def split_subqueries(query: str) -> list[str]:
    """Decompose dual questions cleanly so both halves receive prompt budget coverage."""
    parts = re.split(r"\b(?: e | and | et | und | y | o | or | ou | oder )\b|[?;]", query, flags=re.IGNORECASE)
    cleaned = [p.strip() for p in parts if len(p.strip()) >= 8]
    return cleaned if len(cleaned) >= 2 else [query]


def _chunk_to_dict(ch: IndexedChunk, *, score: float, distance: float, leg: str) -> dict[str, Any]:
    return {
        "id": ch.chunk_id,
        "doc_id": ch.doc_id,
        "document_id": ch.doc_id,
        "organization_id": ch.organization_id,
        "document_name": ch.document_name,
        "tipo": ch.tipo,
        "priority": get_priorita_num(ch.tipo),
        "page": ch.page,
        "chunk_index": ch.chunk_index,
        "revision": ch.revision,
        "valid_from": ch.valid_from,
        "valid_until": ch.valid_until,
        "content": ch.content,
        "score": round(float(score), 6),
        "distance": round(float(distance), 6),
        "matched_leg": leg,
        "metadata": {"tipo": ch.tipo, "fonte": ch.document_name, "page": ch.page, "revision": ch.revision},
    }


def _tenant_bm25_scores(query_tokens: list[str], tenant_chunks: list[IndexedChunk]) -> np.ndarray:
    """Strictly single-tenant BM25 (INV-A1: zero cross-tenant corpus stats)."""
    n = len(tenant_chunks)
    if n == 0 or not query_tokens:
        return np.zeros(n, dtype=np.float64)
    doc_toks = [_lexical_tokens(c.content, expand_cross_lingual=False) for c in tenant_chunks]
    avgdl = sum(len(dt) for dt in doc_toks) / max(n, 1)
    df: dict[str, int] = {}
    q_set = set(query_tokens)
    for dt in doc_toks:
        s = set(dt)
        for t in q_set:
            if t in s:
                df[t] = df.get(t, 0) + 1
    k1, b = 1.2, 0.75
    scores = np.zeros(n, dtype=np.float64)
    for idx, dt in enumerate(doc_toks):
        if not dt:
            continue
        tf: dict[str, int] = {}
        for t in dt:
            if t in q_set:
                tf[t] = tf.get(t, 0) + 1
        dl = len(dt)
        s_val = 0.0
        for t in q_set:
            f = tf.get(t, 0)
            if f <= 0:
                continue
            idf = math.log(1.0 + (n - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
            s_val += idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * dl / max(avgdl, 1.0)))
        scores[idx] = s_val
    return scores


def retrieve_tenant_candidates(
    all_chunks: list[IndexedChunk],
    organization_id: str,
    query: str,
    query_embedding: np.ndarray,
    *,
    mode: str = "vector_only",  # vector_only | exact_cosine | hybrid_rrf
    candidate_k: int = 3,
    prompt_k: int = 3,
    local_reranker: bool = False,
    simulate_hnsw_starvation_pool: int | None = None,
    resolved_entity_hint: str = "",
) -> RetrievalResult:
    """Execute tenant-isolated retrieval matching baseline or Experiment D/E candidate."""
    # STRICT INV-A1: Filter to active, verified, non-revoked chunks of THIS tenant FIRST!
    if mode == "vector_only" and simulate_hnsw_starvation_pool is not None and len(all_chunks) > 0:
        # Diagnostic simulation of baseline unpartitioned HNSW global top-ef_search post-filter starvation!
        mat_all = np.vstack([c.embedding for c in all_chunks])
        sims_all = mat_all @ query_embedding
        global_top = np.argsort(-sims_all, kind="stable")[:simulate_hnsw_starvation_pool]
        tenant_chunks = [
            all_chunks[i]
            for i in global_top
            if all_chunks[i].organization_id == organization_id
            and all_chunks[i].is_active
            and all_chunks[i].index_verified
            and not all_chunks[i].revoked_mid_flight
        ]
    else:
        tenant_chunks = [
            c
            for c in all_chunks
            if c.organization_id == organization_id
            and c.is_active
            and c.index_verified
            and not c.revoked_mid_flight
        ]

    explicit_codes = extract_explicit_codes(query)
    if not tenant_chunks:
        return RetrievalResult(
            candidates_k3=[],
            candidates_k10=[],
            candidates_k20=[],
            selected_for_prompt=[],
            explicit_codes_queried=tuple(explicit_codes),
            explicit_codes_missing=tuple(explicit_codes),
            abstain_recommended=bool(explicit_codes),
            abstain_reason="no_active_tenant_sources",
            mode_used=mode,
        )

    # Exact cosine over THIS tenant's active chunks
    mat = np.vstack([c.embedding for c in tenant_chunks])
    cos_sims = mat @ query_embedding
    cos_dists = 1.0 - cos_sims

    # Track explicit code matches across THIS tenant's active chunks
    matched_codes: list[str] = []
    missing_codes: list[str] = []
    exact_code_hits: set[int] = set()
    for code in explicit_codes:
        hits_for_code = [i for i, c in enumerate(tenant_chunks) if _code_matches_chunk(code, c.content)]
        if hits_for_code:
            matched_codes.append(code)
            exact_code_hits.update(hits_for_code)
        else:
            missing_codes.append(code)

    if mode in {"vector_only", "exact_cosine"}:
        order = np.argsort(cos_dists, kind="stable")
        ranked_all = [
            _chunk_to_dict(tenant_chunks[i], score=float(cos_sims[i]), distance=float(cos_dists[i]), leg="vector")
            for i in order
        ]
        k3 = ranked_all[:3]
        k10 = ranked_all[:10]
        k20 = ranked_all[:20]
        # Baseline rag_context.py behavior: fetch candidate_k first, THEN sort by (priority, distance)
        selected = sorted(ranked_all[:candidate_k], key=lambda r: (r["priority"], r["distance"]))[:prompt_k]
        margin = float(cos_sims[order[0]] - cos_sims[order[1]]) if len(order) > 1 else float(cos_sims[order[0]])
        return RetrievalResult(
            candidates_k3=k3,
            candidates_k10=k10,
            candidates_k20=k20,
            selected_for_prompt=selected,
            explicit_codes_queried=tuple(explicit_codes),
            explicit_codes_matched=tuple(matched_codes),
            explicit_codes_missing=tuple(missing_codes),
            top1_margin=round(margin, 4),
            abstain_recommended=False,  # Baseline vector_only never abstains on missing codes!
            mode_used=mode,
        )

    # ── Experiment D: Hybrid Retrieval (Exact Identity + Tenant BM25 + Trigram + Semantic RRF) ──
    effective_query = f"{query} {resolved_entity_hint}".strip()
    q_tokens = _lexical_tokens(effective_query, expand_cross_lingual=True)
    bm25 = _tenant_bm25_scores(q_tokens, tenant_chunks)

    # Date token boost (exact ISO dates like 2026-12-18)
    iso_dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", effective_query)
    date_hits = {
        i for i, c in enumerate(tenant_chunks) if iso_dates and any(d in c.content for d in iso_dates)
    }

    # Trigram similarity for typos / colloquialisms / exact normalized phrases
    q_tri = _trigrams(effective_query)
    tri_scores = np.array(
        [len(q_tri & _trigrams(c.content)) / max(len(q_tri), 1) for c in tenant_chunks],
        dtype=np.float64,
    )

    # Reciprocal Rank Fusion (RRF, k=60) across semantic + BM25 + trigram legs
    rrf_k = 60.0
    sem_order = np.argsort(-cos_sims, kind="stable")
    lex_order = np.argsort(-bm25, kind="stable")
    tri_order = np.argsort(-tri_scores, kind="stable")

    sem_rank = {int(idx): r + 1 for r, idx in enumerate(sem_order)}
    lex_rank = {int(idx): r + 1 for r, idx in enumerate(lex_order)}
    tri_rank = {int(idx): r + 1 for r, idx in enumerate(tri_order)}

    fused = np.zeros(len(tenant_chunks), dtype=np.float64)
    legs: list[str] = []
    for i, ch in enumerate(tenant_chunks):
        score = 1.0 / (rrf_k + sem_rank[i])
        leg_parts = ["sem"]
        if bm25[i] > 0:
            score += 1.15 / (rrf_k + lex_rank[i])
            leg_parts.append("bm25")
        if tri_scores[i] >= 0.12:
            score += 0.45 / (rrf_k + tri_rank[i])
            leg_parts.append("trgm")
        # Verified identity precedence: exact code match (generated independently of vector top-3!)
        if i in exact_code_hits:
            score += 5.0
            leg_parts.insert(0, "exact_code")
        if i in date_hits:
            score += 1.5
            leg_parts.insert(0, "exact_date")
        # Priority boost BEFORE final cut (Priority 1 dati_struttura > 2 faq > 3 upload > 4 web)
        prio = get_priorita_num(ch.tipo)
        score += (5 - prio) * 0.004
        # Optional local cross-signal reranker (Exp E2): exact phrase / multi-token coverage bonus
        if local_reranker and q_tokens:
            c_low = ch.content.lower()
            cov = sum(1 for t in set(q_tokens) if t in c_low) / max(len(set(q_tokens)), 1)
            score += 0.35 * cov
            if resolved_entity_hint and resolved_entity_hint.lower() in c_low:
                score += 1.25
                leg_parts.insert(0, "entity_exact")
        fused[i] = score
        legs.append("+".join(leg_parts))

    order = np.argsort(-fused, kind="stable")
    ranked_all = [
        _chunk_to_dict(
            tenant_chunks[i],
            score=float(fused[i]),
            distance=float(cos_dists[i]),
            leg=legs[i],
        )
        for i in order
    ]

    k3 = ranked_all[:3]
    k10 = ranked_all[:10]
    k20 = ranked_all[:20]

    # Multi-subquestion minimum covering set within prompt_k budget (Section 4D)
    pool = ranked_all[: max(candidate_k, prompt_k)]
    subqs = split_subqueries(effective_query)
    selected: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    if len(subqs) >= 2 and len(pool) > 1:
        # Pick top chunk covering each independent sub-question first
        for sq in subqs:
            sq_toks = set(_lexical_tokens(sq, expand_cross_lingual=True))
            best_c = None
            best_s = -1.0
            for cand in pool:
                if cand["id"] in used_ids:
                    continue
                c_low = cand["content"].lower()
                overlap = sum(1 for t in sq_toks if t in c_low)
                # Combine sub-question lexical overlap + global fused rank score
                s = overlap * 2.0 + cand["score"]
                if s > best_s:
                    best_s = s
                    best_c = cand
            if best_c is not None and len(selected) < prompt_k:
                selected.append(best_c)
                used_ids.add(best_c["id"])

    for cand in pool:
        if len(selected) >= prompt_k:
            break
        if cand["id"] not in used_ids:
            selected.append(cand)
            used_ids.add(cand["id"])

    margin = float(fused[order[0]] - fused[order[1]]) if len(order) > 1 else float(fused[order[0]])
    abstain = bool(missing_codes)
    abstain_reason = f"missing_explicit_code:{','.join(missing_codes)}" if missing_codes else ""

    return RetrievalResult(
        candidates_k3=k3,
        candidates_k10=k10,
        candidates_k20=k20,
        selected_for_prompt=selected,
        explicit_codes_queried=tuple(explicit_codes),
        explicit_codes_matched=tuple(matched_codes),
        explicit_codes_missing=tuple(missing_codes),
        top1_margin=round(margin, 4),
        abstain_recommended=abstain,
        abstain_reason=abstain_reason,
        mode_used=mode,
    )
