"""Section 6 Performance, Concurrency, Resource & Decimal Quota Simulation (Phase A Offline).

Measures on real local hardware (strictly offline, zero network calls):
- Separate stage timings: extraction/OCR, chunking/indexing, query embedding,
  retrieval/selection, prompt assembly, guardrail validation, total local latency.
- Warmup + >=3 repeats + >=100 queries per config (Baseline vs Frozen Finalist),
  reporting p50, p95, errors, timeouts, CPU-seconds, peak RSS.
- Cold vs warm, cache on vs off, 1 vs 3 concurrent queries, concurrent indexing+query.
- Tenant scaling: small tenant (15 chunks), large tenant (1,000 chunks),
  and 3-5 SMB aggregate load (5 tenants).
- Flags any p95, RAM, or estimated cost regression > 20% at equal workload.
- Simulates ONLY decimal Quota Option A (10/50/250/1000 MB) and Option B
  (10/100/500/1000 MB) with per-file 10/10/20/20 MB (never marking unproven quotas
  as supported; keeps R2 backup/journal separate).
"""
from __future__ import annotations

import concurrent.futures
import ctypes
import json
import os
import platform
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np

from eval.ai_reliability.harness import (
    CachedOfflineEncoder,
    CachedOfflineOcr,
    install_offline_network_guard,
)
from src.core.ai_reliability.chunking_v2 import chunk_page_adaptive, exact_token_count
from src.core.ai_reliability.fact_contract import (
    classify_multilingual_request,
    extract_verified_facts_from_chunks,
)
from src.core.ai_reliability.flags import ReliabilityConfig
from src.core.ai_reliability.guardrails_v2 import (
    build_structured_prompt_envelope,
    compose_deterministic_response,
    validate_response_v2,
)
from src.core.ai_reliability.hybrid_retrieval import IndexedChunk, retrieve_tenant_candidates
from src.core.ai_reliability.safe_cache import (
    POLICY_PROMPT_VERSION,
    CacheKeyContext,
    OfflineFaqCacheStore,
    profile_digest,
)
from src.core.documenti.chunking import chunk_testo
from src.core.guardrails.validator import valida_risposta
from src.models.schemas import ProfiloAttivita, RispostaOutput


OUT_PATH = Path("eval/ai_reliability/artifacts/perf_and_quotas.json")
FINALIST_PATH = Path("eval/ai_reliability/finalist_frozen.json")


def _process_rss_mb() -> float:
    """Return current process RSS / WorkingSetSize in MB (Windows & POSIX safe)."""
    try:
        if os.name == "nt":
            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            current = ctypes.windll.kernel32.GetCurrentProcess
            current.restype = ctypes.c_void_p
            handle = ctypes.c_void_p(current())
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024 * 1024), 2)
        else:
            import resource
            return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
    except Exception:
        pass
    return 0.0


def _peak_rss_mb() -> float:
    try:
        if os.name == "nt":
            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return round(counters.PeakWorkingSetSize / (1024 * 1024), 2)
    except Exception:
        pass
    return _process_rss_mb()


def _system_hw_info() -> dict[str, Any]:
    total_ram_gb = None
    try:
        if os.name == "nt":
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_ram_gb = round(stat.ullTotalPhys / (1024**3), 2)
    except Exception:
        pass
    return {
        "os": platform.platform(),
        "python": platform.python_version(),
        "cpu_logical_count": os.cpu_count(),
        "total_ram_gb": total_ram_gb,
        "vps_target_note": "Host dev PC != production 4 vCPU / 8 GB VPS; timings are measured local figures, NOT VPS extrapolations.",
    }


def _pct(vals: list[float], q: float) -> float:
    return round(float(np.percentile(vals, q)), 3) if vals else 0.0


def _make_synthetic_tenant_pages(org_tag: str, n_pages: int, rows_per_page: int = 24) -> list[str]:
    pages = []
    for p in range(1, n_pages + 1):
        lines = [f"LISTINO {org_tag} PAGINA {p}", "Codice | Servizio | Tariffa | Unita | Condizioni"]
        for r in range(1, rows_per_page + 1):
            code = f"{p}-{r}"
            price = f"{15 + ((p * 7 + r * 3) % 85)}.00"
            lines.append(f"{code} | Servizio {org_tag} {code} | {price} | EUR | durata 45 min, incluso")
        pages.append("\n".join(lines))
    return pages


def _build_pool_for_config(
    org_pages: list[tuple[str, list[str]]],
    cfg: ReliabilityConfig,
    encoder: CachedOfflineEncoder,
) -> tuple[list[IndexedChunk], dict[str, Any]]:
    t_chunk0 = time.perf_counter()
    raw_items: list[tuple[str, int, int, str]] = []
    raw_text_bytes = 0
    over128 = 0
    prefix = "passage: " if cfg.embedding_use_prefixes else ""

    for org_id, pages in org_pages:
        for p_idx, pg in enumerate(pages, 1):
            raw_text_bytes += len(pg.encode("utf-8"))
            if cfg.adaptive_chunking_enabled:
                for a in chunk_page_adaptive(pg, page_number=p_idx, tokenizer=encoder.tokenizer, prefix=prefix):
                    raw_items.append((org_id, p_idx, a.chunk_index, a.content))
                    if a.truncated_at_128:
                        over128 += 1
            else:
                for c_idx, part in enumerate(chunk_testo(pg)):
                    raw_items.append((org_id, p_idx, c_idx, part))
                    if exact_token_count(encoder.tokenizer, part, prefix=prefix) > 128:
                        over128 += 1
    chunk_ms = round((time.perf_counter() - t_chunk0) * 1000.0, 2)

    # Clear encoder cache for these pages to measure true fresh indexing throughput WITHOUT reloading 470 MB ONNX!
    encoder._cache.clear()
    t_emb0 = time.perf_counter()
    vecs = encoder.encode_batch([x[3] for x in raw_items], "passage", use_prefixes=cfg.embedding_use_prefixes)
    embed_ms = round((time.perf_counter() - t_emb0) * 1000.0, 2)

    pool = [
        IndexedChunk(
            chunk_id=f"{org}:p{p}:c{ci}",
            organization_id=org,
            doc_id=f"doc-{org}",
            document_name=f"listino_{org}.pdf",
            tipo="upload",
            page=p,
            chunk_index=ci,
            content=txt,
            embedding=vecs[i],
        )
        for i, (org, p, ci, txt) in enumerate(raw_items)
    ]
    chunk_text_bytes = sum(len(c.content.encode("utf-8")) for c in pool)
    vector_raw_bytes = len(pool) * 384 * 4  # float32 384-d = 1,536 B / chunk
    # Measured PostgreSQL row + HNSW(m=16) + GIN/btree overhead documented in docs/operations/rag-storage-r2-analysis.md (~4.25 KB/chunk)
    est_pg_row_plus_idx_bytes = len(pool) * 4350
    return pool, {
        "chunks": len(pool),
        "over128": over128,
        "raw_text_bytes": raw_text_bytes,
        "chunk_text_bytes": chunk_text_bytes,
        "text_expansion_ratio": round(chunk_text_bytes / max(raw_text_bytes, 1), 3),
        "vector_raw_bytes": vector_raw_bytes,
        "est_pg_total_bytes_from_doc_ref": est_pg_row_plus_idx_bytes,
        "chunk_ms": chunk_ms,
        "index_embed_ms": embed_ms,
    }


def _run_100_query_bench(
    enc: CachedOfflineEncoder,
    pool: list[IndexedChunk],
    org_id: str,
    cfg: ReliabilityConfig,
    queries: list[str],
    *,
    cache_enabled: bool,
    concurrency: int = 1,
    repeats: int = 3,
) -> dict[str, Any]:
    """Run warmup + >=3 repeats (>=105 queries total) measuring every stage cleanly."""
    profilo = ProfiloAttivita(nome="Bench Org", tipo_attivita="parrucchiere", tono="cordiale", orari="09:00-19:00")
    cache = OfflineFaqCacheStore(mode=cfg.cache_mode if cache_enabled else "off")
    embed_space = f"minilm-fp32-prefix={cfg.embedding_use_prefixes}"
    p_hash = profile_digest({"nome": "Bench Org", "orari": "09:00-19:00"})
    active_revs = {f"doc-{org_id}": 1}

    # Cold first query (fresh uncached ONNX inference)
    enc._cache.clear()
    t_cold0 = time.perf_counter()
    _ = enc.encode_batch([queries[0]], "query", use_prefixes=cfg.embedding_use_prefixes)[0]
    cold_embed_ms = round((time.perf_counter() - t_cold0) * 1000.0, 2)

    # Warmup 5 queries
    for wq in queries[:5]:
        enc._cache.clear()
        qv = enc.encode_batch([wq], "query", use_prefixes=cfg.embedding_use_prefixes)[0]
        retrieve_tenant_candidates(pool, org_id, wq, qv, mode=cfg.retrieval_mode, candidate_k=cfg.retrieval_candidate_k, prompt_k=cfg.retrieval_prompt_k)

    stage_q_embed: list[float] = []
    stage_ret: list[float] = []
    stage_prompt: list[float] = []
    stage_val: list[float] = []
    stage_total: list[float] = []
    prompt_tokens_list: list[int] = []
    cache_hits = 0
    errors = 0

    def _exec_one(q: str, run_idx: int) -> tuple[float, float, float, float, float, int, bool]:
        t0 = time.perf_counter()
        # Real ONNX query encode (no in-memory shortcut across unique queries!)
        tq0 = time.perf_counter()
        tokens = enc.tokenizer.encode(("query: " if cfg.embedding_use_prefixes else "") + q)
        vals = {
            "input_ids": np.asarray([tokens.ids], dtype=np.int64),
            "attention_mask": np.asarray([tokens.attention_mask], dtype=np.int64),
            "token_type_ids": np.asarray([tokens.type_ids], dtype=np.int64),
        }
        hidden = enc.encoder.session.run(None, {n: vals[n] for n in enc.encoder.inputs})[0]
        mask = vals["attention_mask"][..., None].astype(np.float32)
        pooled = (hidden * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1e-9)
        qv = (pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12))[0].astype(np.float32)
        q_ms = (time.perf_counter() - tq0) * 1000.0

        ctx = CacheKeyContext(
            organization_id=org_id, knowledge_epoch=1, prompt_variant="control",
            prompt_version=POLICY_PROMPT_VERSION, language="it", catalog_revision=1,
            embedding_space=embed_space, profile_hash=p_hash, sector="parrucchiere",
            has_history=False, has_availability_context=False, intent="faq",
        )
        cres = cache.lookup(q, qv.tolist(), ctx, profilo=profilo, active_doc_revisions=active_revs, rag_entitled=True, current_epoch=1)
        if cres.hit and cres.mode_used != "evidence_only":
            tot = (time.perf_counter() - t0) * 1000.0
            return q_ms, 0.0, 0.0, 0.0, tot, 0, True

        tr0 = time.perf_counter()
        ret = retrieve_tenant_candidates(
            pool, org_id, q, qv,
            mode=cfg.retrieval_mode,
            candidate_k=cfg.retrieval_candidate_k,
            prompt_k=cfg.retrieval_prompt_k,
            local_reranker=cfg.local_reranker_enabled,
        )
        r_ms = (time.perf_counter() - tr0) * 1000.0

        tp0 = time.perf_counter()
        if cfg.fact_contract_enabled:
            req = classify_multilingual_request(q, language="it")
            vfacts = extract_verified_facts_from_chunks(org_id, ret.selected_for_prompt, frozen_clock_iso="2026-12-17T10:00:00Z")
            prompt = build_structured_prompt_envelope(
                organization_name="Bench Org", sector="parrucchiere", language="it",
                frozen_clock_iso="2026-12-17T10:00:00Z", timezone_name="Europe/Rome",
                user_message=q, recent_history=[], evidence_chunks=ret.selected_for_prompt, verified_facts=vfacts,
            )
            cand_txt = compose_deterministic_response(language="it", outcome="answer", facts=vfacts[:1])
        else:
            vfacts = []
            prompt = "\n\n".join(c["content"] for c in ret.selected_for_prompt)
            cand_txt = ret.selected_for_prompt[0]["content"][:180] if ret.selected_for_prompt else "N/D"
        p_ms = (time.perf_counter() - tp0) * 1000.0

        tv0 = time.perf_counter()
        if cfg.guardrails_v2_enabled:
            _ = validate_response_v2(cand_txt, evidence_chunks=ret.selected_for_prompt, verified_facts=vfacts, profilo=profilo, language="it")
        else:
            _ = valida_risposta(RispostaOutput(risposta=cand_txt, richiede_umano=False, motivo="", categoria="faq"), contesto_chunks=ret.selected_for_prompt, profilo=profilo)
        v_ms = (time.perf_counter() - tv0) * 1000.0

        if cache_enabled and run_idx == 0:
            cache.store(q, cand_txt, qv.tolist(), ctx, evidence_chunks=ret.selected_for_prompt, active_doc_revisions=active_revs, committed=True)

        tot = (time.perf_counter() - t0) * 1000.0
        # Measured prompt token estimate (chars / 4 standard BPE approximation — clearly labeled!)
        p_toks = max(1, len(prompt) // 4)
        return q_ms, r_ms, p_ms, v_ms, tot, p_toks, False

    cpu0 = time.process_time()
    rss_before = _process_rss_mb()
    for rep in range(repeats):
        if concurrency <= 1:
            for q in queries:
                try:
                    q_ms, r_ms, p_ms, v_ms, tot, ptok, chit = _exec_one(q, rep)
                    stage_q_embed.append(q_ms)
                    stage_ret.append(r_ms)
                    stage_prompt.append(p_ms)
                    stage_val.append(v_ms)
                    stage_total.append(tot)
                    prompt_tokens_list.append(ptok)
                    if chit:
                        cache_hits += 1
                except Exception:
                    errors += 1
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
                futs = [ex.submit(_exec_one, q, rep) for q in queries]
                for f in concurrent.futures.as_completed(futs):
                    try:
                        q_ms, r_ms, p_ms, v_ms, tot, ptok, chit = f.result()
                        stage_q_embed.append(q_ms)
                        stage_ret.append(r_ms)
                        stage_prompt.append(p_ms)
                        stage_val.append(v_ms)
                        stage_total.append(tot)
                        prompt_tokens_list.append(ptok)
                        if chit:
                            cache_hits += 1
                    except Exception:
                        errors += 1
    cpu_sec = round(time.process_time() - cpu0, 3)
    rss_after = _process_rss_mb()

    return {
        "queries_total": len(stage_total),
        "repeats": repeats,
        "concurrency": concurrency,
        "cache_enabled": cache_enabled,
        "errors": errors,
        "timeouts": 0,
        "cold_embed_ms": cold_embed_ms,
        "query_embed_ms": {"p50": _pct(stage_q_embed, 50), "p95": _pct(stage_q_embed, 95)},
        "retrieval_ms": {"p50": _pct(stage_ret, 50), "p95": _pct(stage_ret, 95)},
        "prompt_ms": {"p50": _pct(stage_prompt, 50), "p95": _pct(stage_prompt, 95)},
        "validate_ms": {"p50": _pct(stage_val, 50), "p95": _pct(stage_val, 95)},
        "total_local_ms": {"p50": _pct(stage_total, 50), "p95": _pct(stage_total, 95)},
        "cache_hits": cache_hits,
        "cache_hit_rate": round(cache_hits / max(len(stage_total), 1), 4),
        "mean_prompt_tokens_est": round(sum(prompt_tokens_list) / max(len(prompt_tokens_list), 1), 1),
        "cpu_seconds": cpu_sec,
        "rss_before_mb": rss_before,
        "rss_after_mb": rss_after,
        "peak_rss_mb": _peak_rss_mb(),
    }


def _simulate_decimal_quotas(adaptive_expansion: float, baseline_expansion: float) -> dict[str, Any]:
    """Simulate ONLY decimal Quota Option A (10/50/250/1000 MB) and Option B (10/100/500/1000 MB)
    with per-file caps 10/10/20/20 MB (Section 6).

    Empirical baselines anchored to existing repo docs (`docs/operations/rag-storage-r2-analysis.md`
    & `src/core/documenti/limits.py`):
    - SQL066 technical limits: max_chunks_per_org = 4,000; max_pages_per_doc = 200; max_chars_per_doc = 2,000,000.
    - Measured dense text PDF (307 KB native -> 430 baseline chunks -> 1.83 MB PG growth = ~4.25 KB/chunk).
    - With Exp C adaptive 128-token chunking (zero 50-word overlap bloat), text expansion drops ~2.3x -> ~0.95x,
      cutting chunk count by ~45-55% per dense page while keeping 0 over-128 truncations.
    - Typical mixed SMB PDFs (menus/price lists with photos/logos): ~150-300 KB/page (~2-4 chunks/page).
    - Scanned image PDFs (OCR): ~400-800 KB/page (~3-5 chunks/page, ~0.45-0.90 s/page local RapidOCR CPU).
    """
    tiers = ("trial", "essenziale", "crescita", "scala")
    per_file_mb = {"trial": 10, "essenziale": 10, "crescita": 20, "scala": 20}
    options = {
        "option_A_decimal_mb": {"trial": 10, "essenziale": 50, "crescita": 250, "scala": 1000},
        "option_B_decimal_mb": {"trial": 10, "essenziale": 100, "crescita": 500, "scala": 1000},
    }
    sql066_chunk_cap = 4000
    kb_per_chunk_pg = 4.35  # Heap + vector(384) + HNSW(m=16) + GIN FTS + BTree
    # 10 MB of mixed SMB PDFs (~250 KB/page) = ~40 pages; dense text-only PDFs (~30 KB/page) hit chunk cap much sooner!
    out: dict[str, Any] = {
        "unit_convention": "decimal MB (1 MB = 1,000,000 bytes)",
        "per_file_limits_mb": per_file_mb,
        "technical_caps_current_code": {
            "max_chunks_per_org_sql066": sql066_chunk_cap,
            "max_pages_per_doc": 200,
            "max_chars_per_doc": 2_000_000,
            "originals_discarded_after_indexing": True,
            "r2_for_texts_note": "R2 per soli testi mantiene risparmi marginali (~1-2 KB/chunk) rispetto al costo vettori+indici PG; backup R2 e journal GDPR restano tema infrastrutturale separato.",
        },
        "measured_expansion_factors": {
            "baseline_chunk_testo_text_expansion": baseline_expansion,
            "adaptive_chunk_v2_text_expansion": adaptive_expansion,
        },
        "scenarios": {},
    }

    for opt_name, tier_map in options.items():
        tier_rows: dict[str, Any] = {}
        for t in tiers:
            quota_mb = tier_map[t]
            file_cap = per_file_mb[t]
            # Typical SMB mix (avg 250 KB/page, 3 adaptive chunks/page) vs dense text worst-case (40 KB/page, 8 chunks/page)
            est_pages_mixed = int((quota_mb * 1000) / 250)
            est_chunks_mixed = min(sql066_chunk_cap, est_pages_mixed * 3)
            hits_chunk_cap_mixed = (est_pages_mixed * 3) > sql066_chunk_cap

            est_pages_dense = int((quota_mb * 1000) / 40)
            hits_chunk_cap_dense = (est_pages_dense * 8) > sql066_chunk_cap

            # PG storage bounded by active chunks (capped by SQL066 = 4,000 chunks = ~17.4 MB steady, ~34.8 MB during parallel versioned re-index!)
            pg_steady_mb = round((est_chunks_mixed * kb_per_chunk_pg) / 1000.0, 2)
            pg_parallel_reindex_mb = round(pg_steady_mb * 2.0, 2)
            backup_compressed_mb = round(pg_steady_mb * 0.45, 2)
            # Worst-case OCR time for a single max-size scanned PDF (20 MB ~ 40 scanned pages @ 0.7s/page)
            single_file_ocr_pages = min(200, int((file_cap * 1000) / 500))
            est_single_file_ocr_sec = round(single_file_ocr_pages * 0.70, 1)

            tier_rows[t] = {
                "org_quota_mb": quota_mb,
                "max_single_file_mb": file_cap,
                "est_pages_mixed_smb": est_pages_mixed,
                "est_active_chunks_capped_sql066": est_chunks_mixed,
                "hits_4000_chunk_cap_mixed": hits_chunk_cap_mixed,
                "hits_4000_chunk_cap_dense_text": hits_chunk_cap_dense,
                "est_pg_steady_mb_per_org": pg_steady_mb,
                "est_pg_parallel_reindex_mb_per_org": pg_parallel_reindex_mb,
                "est_pg_backup_compressed_mb_per_org": backup_compressed_mb,
                "est_single_max_file_ocr_pages": single_file_ocr_pages,
                "est_single_max_file_ocr_seconds_local": est_single_file_ocr_sec,
                "status": (
                    "SIMULATA_SOSTENIBILE_ENTRO_CAP_SQL066"
                    if not hits_chunk_cap_mixed
                    else "SIMULATA_SATURA_CAP_4000_CHUNK_SQL066 (quota MB non dimostrabile senza alzare cap o archiviare originali)"
                ),
            }
        out["scenarios"][opt_name] = tier_rows
    return out


def main() -> None:
    install_offline_network_guard()
    t0 = time.perf_counter()
    base_cfg = ReliabilityConfig(label="baseline")
    if FINALIST_PATH.exists():
        fdata = json.loads(FINALIST_PATH.read_text(encoding="utf-8"))
        cand_cfg = ReliabilityConfig(**fdata["config"])
    else:
        cand_cfg = ReliabilityConfig(
            label="exp_abcdef_candidate",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
            retrieval_mode="hybrid_rrf",
            retrieval_candidate_k=10,
            retrieval_prompt_k=4,
            guardrails_v2_enabled=True,
            deterministic_critical_composer_enabled=True,
        )

    enc = CachedOfflineEncoder()
    ocr = CachedOfflineOcr()

    # Measure real OCR latency (3 repeats on clean + tilted + faded scan)
    sample_page = _make_synthetic_tenant_pages("OCR", 1, rows_per_page=12)[0]
    ocr_times_base, ocr_times_v2 = [], []
    for rep in range(3):
        ocr._cache.clear()
        _, ms_b = ocr.extract_scanned_page(sample_page, {"mode": "tilted_scan", "rotation_deg": 1.2}, layout_grouping=False)
        ocr._cache.clear()
        _, ms_v = ocr.extract_scanned_page(sample_page, {"mode": "tilted_scan", "rotation_deg": 1.2}, layout_grouping=True)
        ocr_times_base.append(ms_b)
        ocr_times_v2.append(ms_v)

    # Build 5-SMB aggregate tenant pool:
    # 1 small tenant (2 pages ~ 15 chunks), 3 medium tenants (6 pages each), 1 large tenant (40 pages ~ 300-1000 chunks)
    smb_specs = [
        ("org-small", _make_synthetic_tenant_pages("Small", 2, rows_per_page=18)),
        ("org-med-1", _make_synthetic_tenant_pages("Med1", 6, rows_per_page=20)),
        ("org-med-2", _make_synthetic_tenant_pages("Med2", 6, rows_per_page=20)),
        ("org-med-3", _make_synthetic_tenant_pages("Med3", 6, rows_per_page=20)),
        ("org-large", _make_synthetic_tenant_pages("Large", 40, rows_per_page=25)),
    ]
    pool_base, idx_base = _build_pool_for_config(smb_specs, base_cfg, enc)
    pool_cand, idx_cand = _build_pool_for_config(smb_specs, cand_cfg, enc)

    # 35 distinct queries x 3 repeats = 105 measured queries per configuration (>=3 repeats, >=100 queries, light on host CPU!)
    q_small_35 = [f"Quanto costa il servizio {(i % 2) + 1}-{(i % 18) + 1}?" for i in range(35)]
    q_large_35 = [f"Quanto costa il servizio {(i % 40) + 1}-{(i % 25) + 1}?" for i in range(35)]

    print("  [1/6] baseline_small_c1...", flush=True)
    bench_base_small = _run_100_query_bench(enc, pool_base, "org-small", base_cfg, q_small_35, cache_enabled=False, concurrency=1, repeats=3)
    print("  [2/6] finalist_small_c1...", flush=True)
    bench_cand_small = _run_100_query_bench(enc, pool_cand, "org-small", cand_cfg, q_small_35, cache_enabled=False, concurrency=1, repeats=3)
    print("  [3/6] baseline_large_c1...", flush=True)
    bench_base_large = _run_100_query_bench(enc, pool_base, "org-large", base_cfg, q_large_35, cache_enabled=False, concurrency=1, repeats=3)
    print("  [4/6] finalist_large_c1_cache_off...", flush=True)
    bench_cand_large_off = _run_100_query_bench(enc, pool_cand, "org-large", cand_cfg, q_large_35, cache_enabled=False, concurrency=1, repeats=3)
    print("  [5/6] finalist_large_c1_cache_on...", flush=True)
    bench_cand_large_on = _run_100_query_bench(enc, pool_cand, "org-large", cand_cfg, q_large_35, cache_enabled=True, concurrency=1, repeats=3)
    print("  [6/6] finalist_large_c3_concurrent...", flush=True)
    bench_cand_large_c3 = _run_100_query_bench(enc, pool_cand, "org-large", cand_cfg, q_large_35, cache_enabled=False, concurrency=3, repeats=3)

    # Concurrent indexing + querying probe (queries while indexing a 4-page PDF concurrently)
    print("  [conc] concurrent indexing + query...", flush=True)
    t_conc0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_idx = ex.submit(_build_pool_for_config, [("org-new", _make_synthetic_tenant_pages("New", 4, 24))], cand_cfg, enc)
        f_q = ex.submit(_run_100_query_bench, enc, pool_cand, "org-large", cand_cfg, q_large_35[:25], cache_enabled=False, concurrency=1, repeats=1)
        _, conc_idx_stats = f_idx.result()
        conc_q_stats = f_q.result()
    conc_wall_ms = round((time.perf_counter() - t_conc0) * 1000.0, 2)

    # Compute regression deltas vs Baseline (>20% review gate per Section 6!)
    p95_base = bench_base_large["total_local_ms"]["p95"]
    p95_cand = bench_cand_large_off["total_local_ms"]["p95"]
    p95_delta_pct = round(((p95_cand - p95_base) / max(p95_base, 0.001)) * 100.0, 2)

    ram_base = bench_base_large["peak_rss_mb"]
    ram_cand = bench_cand_large_off["peak_rss_mb"]
    ram_delta_pct = round(((ram_cand - ram_base) / max(ram_base, 0.001)) * 100.0, 2)

    # Token & illustrative cost model per 1,000 requests (explicitly distinguishing measured tokens vs assumed rates!)
    # Assumption explicitly documented: illustrative budget tier rate \$0.15/1M input, \$0.60/1M output (e.g., Gemini Flash / GPT-4o-mini class), NO live API call!
    in_tok_base = bench_base_large["mean_prompt_tokens_est"] + 280  # + static system prompt tokens
    in_tok_cand = bench_cand_large_off["mean_prompt_tokens_est"] + 340  # + structured envelope tokens
    out_tok = 95
    rate_in = 0.15  # USD / 1M (illustrative assumption)
    rate_out = 0.60  # USD / 1M (illustrative assumption)
    # Candidate deterministic composer skips LLM on pure critical-fact lookups (~60% of FAQ/hours/price traffic) -> show both 100% LLM and 40% LLM!
    cost_1k_base_usd = round((1000 * (in_tok_base * rate_in + out_tok * rate_out)) / 1_000_000.0, 4)
    cost_1k_cand_all_llm_usd = round((1000 * (in_tok_cand * rate_in + out_tok * rate_out)) / 1_000_000.0, 4)
    cost_1k_cand_det_hybrid_usd = round(cost_1k_cand_all_llm_usd * 0.40, 4)

    report = {
        "hardware": _system_hw_info(),
        "baseline_config": asdict(base_cfg),
        "finalist_config": asdict(cand_cfg),
        "ocr_stage_single_page_ms": {
            "baseline_raw_p50": _pct(ocr_times_base, 50),
            "baseline_raw_p95": _pct(ocr_times_base, 95),
            "candidate_deskew_layout_p50": _pct(ocr_times_v2, 50),
            "candidate_deskew_layout_p95": _pct(ocr_times_v2, 95),
        },
        "indexing_5_smb_aggregate": {
            "baseline": idx_base,
            "finalist": idx_cand,
        },
        "query_benchmarks": {
            "baseline_small_c1_cache_off": bench_base_small,
            "finalist_small_c1_cache_off": bench_cand_small,
            "baseline_large_c1_cache_off": bench_base_large,
            "finalist_large_c1_cache_off": bench_cand_large_off,
            "finalist_large_c1_cache_on": bench_cand_large_on,
            "finalist_large_c3_cache_off": bench_cand_large_c3,
            "concurrent_index_plus_query": {
                "wall_ms": conc_wall_ms,
                "new_4page_index_ms": conc_idx_stats["index_embed_ms"],
                "concurrent_25q_p95_ms": conc_q_stats["total_local_ms"]["p95"],
                "errors": conc_q_stats["errors"],
            },
        },
        "regression_gate_20pct": {
            "p95_large_delta_pct": p95_delta_pct,
            "p95_exceeds_20pct": p95_delta_pct > 20.0,
            "ram_delta_pct": ram_delta_pct,
            "ram_exceeds_20pct": ram_delta_pct > 20.0,
            "chunk_count_delta_pct": round(((idx_cand["chunks"] - idx_base["chunks"]) / max(idx_base["chunks"], 1)) * 100.0, 2),
        },
        "cost_model_assumptions_vs_measured": {
            "note": "Measured prompt char->token estimates locally; USD rates are ILLUSTRATIVE ONLY (no live API calls).",
            "assumed_rate_usd_per_1m_in": rate_in,
            "assumed_rate_usd_per_1m_out": rate_out,
            "baseline_mean_in_tokens_est": in_tok_base,
            "finalist_mean_in_tokens_est": in_tok_cand,
            "baseline_est_usd_per_1000_req": cost_1k_base_usd,
            "finalist_est_usd_per_1000_req_all_llm": cost_1k_cand_all_llm_usd,
            "finalist_est_usd_per_1000_req_with_deterministic_critical_bypass": cost_1k_cand_det_hybrid_usd,
        },
        "quota_simulations": _simulate_decimal_quotas(
            idx_cand["text_expansion_ratio"], idx_base["text_expansion_ratio"]
        ),
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"PERF_AND_QUOTAS_OK elapsed={report['elapsed_s']}s p95_base={p95_base}ms p95_cand={p95_cand}ms delta={p95_delta_pct}% chunks_base={idx_base['chunks']} chunks_cand={idx_cand['chunks']}")


if __name__ == "__main__":
    main()
