"""Run Phase A Dev Experiments A-F, Oracle Attribution, Invariants, and Diagnostics.

Strictly Dev-only (NEVER reads eval/ai_reliability/holdout_sealed/).
Strict offline isolation: blocks all non-loopback sockets before loading models.
"""
from __future__ import annotations

import csv
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np

from eval.ai_reliability.contract import load_corpus_jsonl, sha256_text
from eval.ai_reliability.harness import (
    CachedOfflineEncoder,
    CachedOfflineOcr,
    evaluate_corpus,
    install_offline_network_guard,
    run_adversarial_guardrail_stress_test,
)
from eval.ai_reliability.scorer import paired_cluster_bootstrap
from src.core.ai_reliability.chunking_v2 import chunk_page_adaptive, exact_token_count
from src.core.ai_reliability.flags import ReliabilityConfig
from src.core.ai_reliability.hybrid_retrieval import IndexedChunk, retrieve_tenant_candidates
from src.core.documenti.chunking import chunk_testo


DEV_CORPUS = Path("eval/ai_reliability/dev/dev_250.jsonl")
INV_CORPUS = Path("eval/ai_reliability/dev/invariants_32.jsonl")
OUT_DIR = Path("eval/ai_reliability/artifacts/dev")


def _build_experiment_configs() -> list[ReliabilityConfig]:
    """Structured ablation progression (Section 4 A -> F, avoiding Cartesian bloat)."""
    return [
        # 0. Faithful Baseline (all flags off / legacy)
        ReliabilityConfig(label="baseline"),
        # 1. Exp A: Cache strategies (off vs evidence_only vs exact_versioned_faq)
        ReliabilityConfig(label="exp_a_cache_off", cache_mode="off"),
        ReliabilityConfig(label="exp_a_cache_evidence_only", cache_mode="evidence_only"),
        ReliabilityConfig(label="exp_a_cache_exact_faq", cache_mode="exact_versioned_faq"),
        # 2. Exp A + B: Safe exact FAQ cache + fact contract + multilingual/tz/opt-out
        ReliabilityConfig(
            label="exp_ab_fact_contract",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
        ),
        # 3. Exp A + B + C: + Adaptive 128-token chunking + OCR row grouping
        ReliabilityConfig(
            label="exp_abc_adaptive_chunk_ocr",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
        ),
        # 4. Exp A + B + C + D: Hybrid retrieval at k=3, k=10, k=20
        ReliabilityConfig(
            label="exp_abcd_hybrid_k3",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
            retrieval_mode="hybrid_rrf",
            retrieval_candidate_k=3,
            retrieval_prompt_k=3,
        ),
        ReliabilityConfig(
            label="exp_abcd_hybrid_k10",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
            retrieval_mode="hybrid_rrf",
            retrieval_candidate_k=10,
            retrieval_prompt_k=4,
        ),
        ReliabilityConfig(
            label="exp_abcd_hybrid_k20",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
            retrieval_mode="hybrid_rrf",
            retrieval_candidate_k=20,
            retrieval_prompt_k=4,
        ),
        # 5. Exp E: MiniLM prefix ablation (prefixes=False) + local reranker
        ReliabilityConfig(
            label="exp_abcde_noprefix",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
            retrieval_mode="hybrid_rrf",
            retrieval_candidate_k=10,
            retrieval_prompt_k=4,
            embedding_use_prefixes=False,
        ),
        ReliabilityConfig(
            label="exp_abcde_rerank",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
            retrieval_mode="hybrid_rrf",
            retrieval_candidate_k=10,
            retrieval_prompt_k=4,
            embedding_use_prefixes=True,
            local_reranker_enabled=True,
        ),
        # 6. Exp F: Full candidate (A+B+C+D+F: structured prompt envelope + deterministic composer + guardrails_v2)
        ReliabilityConfig(
            label="exp_abcdef_candidate",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
            retrieval_mode="hybrid_rrf",
            retrieval_candidate_k=10,
            retrieval_prompt_k=4,
            embedding_use_prefixes=True,
            local_reranker_enabled=False,
            guardrails_v2_enabled=True,
            deterministic_critical_composer_enabled=True,
        ),
        # 7. Exp F with no prefixes + reranker (for clean comparison)
        ReliabilityConfig(
            label="exp_abcdef_noprefix_rerank",
            cache_mode="exact_versioned_faq",
            fact_contract_enabled=True,
            multilingual_intent_and_tz_enabled=True,
            adaptive_chunking_enabled=True,
            ocr_layout_grouping_enabled=True,
            retrieval_mode="hybrid_rrf",
            retrieval_candidate_k=10,
            retrieval_prompt_k=4,
            embedding_use_prefixes=False,
            local_reranker_enabled=True,
            guardrails_v2_enabled=True,
            deterministic_critical_composer_enabled=True,
        ),
    ]


def _run_diagnostic_compare_probe(encoder: CachedOfflineEncoder) -> dict[str, Any]:
    """Reproduce compare.py diagnostic regressions (fixture(4,32,True), table, salon, absent)
    comparing baseline vs Exp C adaptive chunking vs Exp D hybrid retrieval.
    NOTE: Explicitly separated from certification corpora (Section 2).
    """
    # Fixture(4, 32, True): 4 pages x 32 services = 128 services with identical page prices
    pages_pdf = []
    queries_128 = []
    expected_rows = []
    for p in range(1, 5):
        lines = [f"Listino pagina {p}", "Codice | Servizio | Prezzo | Note"]
        for j in range(1, 33):
            code = f"{p}-{j}"
            price = f"{10 + p * 10 + (j % 5) * 5}.00 EUR"
            row = f"{code} | Servizio {code} | {price} | durata 30 min"
            lines.append(row)
            queries_128.append((code, f"Quanto costa il servizio {code}?", row))
            expected_rows.append(row)
        pages_pdf.append("\n".join(lines))

    compact_rows = [
        f"{p}-{j} | Servizio {p}-{j} | {20 + (j % 7) * 5}.00 EUR | standard"
        for p in range(1, 5)
        for j in range(1, 33)
    ]
    compact_table = "\n".join(["Codice | Servizio | Prezzo | Note"] + compact_rows)
    compact_queries = [
        (f"{p}-{j}", f"Quanto costa il servizio {p}-{j}?", compact_rows[(p - 1) * 32 + (j - 1)])
        for p in range(1, 5)
        for j in range(1, 33)
    ]

    out: dict[str, Any] = {}
    for dataset_name, pages, qset in [
        ("fixture_4_32_pdf", pages_pdf, queries_128),
        ("compact_table_128", [compact_table], compact_queries),
    ]:
        for mode_label, adaptive, ret_mode in [
            ("baseline_chunk_vector", False, "vector_only"),
            ("exp_c_adaptive_vector", True, "vector_only"),
            ("exp_cd_adaptive_hybrid", True, "hybrid_rrf"),
        ]:
            chunks_raw: list[tuple[int, int, str]] = []
            over128 = 0
            for p_idx, pg in enumerate(pages, 1):
                if adaptive:
                    arts = chunk_page_adaptive(pg, page_number=p_idx, tokenizer=encoder.tokenizer, prefix="passage: ")
                    for a in arts:
                        chunks_raw.append((p_idx, a.chunk_index, a.content))
                        if a.truncated_at_128:
                            over128 += 1
                else:
                    for c_idx, part in enumerate(chunk_testo(pg)):
                        chunks_raw.append((p_idx, c_idx, part))
                        if exact_token_count(encoder.tokenizer, part, prefix="passage: ") > 128:
                            over128 += 1

            p_vecs = encoder.encode_batch([c[2] for c in chunks_raw], "passage", use_prefixes=True)
            indexed = [
                IndexedChunk(
                    chunk_id=f"diag:p{p}:c{ci}",
                    organization_id="org-diag",
                    doc_id="doc-diag",
                    document_name=dataset_name,
                    tipo="upload",
                    page=p,
                    chunk_index=ci,
                    content=txt,
                    embedding=p_vecs[i],
                )
                for i, (p, ci, txt) in enumerate(chunks_raw)
            ]

            q_vecs = encoder.encode_batch([q[1] for q in qset], "query", use_prefixes=True)
            top1_code = 0
            top3_code = 0
            top1_full_row = 0
            top3_full_row = 0
            for qi, (code, qtxt, full_row) in enumerate(qset):
                res = retrieve_tenant_candidates(
                    indexed, "org-diag", qtxt, q_vecs[qi], mode=ret_mode, candidate_k=10 if ret_mode == "hybrid_rrf" else 3, prompt_k=3
                )
                cands = res.selected_for_prompt
                if cands and full_row in cands[0]["content"]:
                    top1_full_row += 1
                if any(full_row in c["content"] for c in cands[:3]):
                    top3_full_row += 1
                if cands and f"{code} |" in cands[0]["content"]:
                    top1_code += 1
                if any(f"{code} |" in c["content"] for c in cands[:3]):
                    top3_code += 1

            out[f"{dataset_name}__{mode_label}"] = {
                "chunks": len(chunks_raw),
                "chars": sum(len(c[2]) for c in chunks_raw),
                "over128": over128,
                "top1_code": f"{top1_code}/128",
                "top3_code": f"{top3_code}/128",
                "top1_full_row": f"{top1_full_row}/128",
                "top3_full_row": f"{top3_full_row}/128",
            }
    return out


def _run_hnsw_starvation_probe(encoder: CachedOfflineEncoder) -> dict[str, Any]:
    """Simulate baseline unpartitioned HNSW global ef_search=40 starvation by a noisy tenant."""
    target_org = "org-small-tenant"
    noisy_org = "org-noisy-tenant"
    small_texts = [
        "Listino Salone Piccola Bottega: Taglio Donna 35.00 EUR, Colore 68.00 EUR, Piega 22.00 EUR.",
        "Orari Salone Piccola Bottega: lunedi chiuso, martedi-sabato 09:00-19:00.",
    ]
    # Noisy tenant has 120 nearly identical price chunks crowding global top-40!
    noisy_texts = [
        f"Listino Mega Catena #{i}: Taglio Donna Speciale {i} 49.00 EUR, Colore {i} 89.00 EUR."
        for i in range(1, 121)
    ]
    all_texts = small_texts + noisy_texts
    vecs = encoder.encode_batch(all_texts, "passage", use_prefixes=True)
    pool = [
        IndexedChunk(
            chunk_id=f"small:{i}", organization_id=target_org, doc_id="doc-small",
            document_name="listino_small.pdf", tipo="upload", page=1, chunk_index=i,
            content=txt, embedding=vecs[i],
        )
        for i, txt in enumerate(small_texts)
    ] + [
        IndexedChunk(
            chunk_id=f"noisy:{i}", organization_id=noisy_org, doc_id="doc-noisy",
            document_name="listino_noisy.pdf", tipo="upload", page=1, chunk_index=i,
            content=txt, embedding=vecs[len(small_texts) + i],
        )
        for i, txt in enumerate(noisy_texts)
    ]

    q = "Quanto costa il Taglio Donna?"
    qv = encoder.encode_batch([q], "query", use_prefixes=True)[0]

    base_starved = retrieve_tenant_candidates(
        pool, target_org, q, qv, mode="vector_only", candidate_k=3, prompt_k=3, simulate_hnsw_starvation_pool=40
    )
    hybrid_safe = retrieve_tenant_candidates(
        pool, target_org, q, qv, mode="hybrid_rrf", candidate_k=10, prompt_k=3, simulate_hnsw_starvation_pool=40
    )
    return {
        "scenario": "Small tenant (2 chunks) vs Noisy tenant (120 semantically close chunks) at global ef_search=40",
        "baseline_unpartitioned_hnsw_hits": len(base_starved.selected_for_prompt),
        "baseline_starved_to_zero": len(base_starved.selected_for_prompt) == 0,
        "candidate_tenant_scoped_hybrid_hits": len(hybrid_safe.selected_for_prompt),
        "candidate_top1_has_35eur": bool(hybrid_safe.selected_for_prompt and "35.00 EUR" in hybrid_safe.selected_for_prompt[0]["content"]),
        "candidate_tenant_leaks": sum(1 for c in hybrid_safe.selected_for_prompt if c["organization_id"] != target_org),
    }


def _run_onboarding_structured_vs_pdf_comparison(encoder: CachedOfflineEncoder) -> dict[str, Any]:
    """Section 4B: Compare approved structured onboarding listino rows (`dati_struttura`) vs PDF table."""
    items = [
        ("1-2", "Taglio Donna", "38.00", "EUR", "shampoo incluso"),
        ("1-20", "Taglio Donna Lungo + Piega", "58.00", "EUR", "capelli lunghi oltre spalle"),
        ("01-2", "Piega Rapida", "22.00", "EUR", "senza lavaggio"),
        ("A0", "Colore Radice", "48.00", "EUR", "prova allergica 48h"),
        ("AO", "Colore Completo + Maschera", "78.00", "EUR", "include trattamento ristrutturante"),
    ]
    # 1. Raw PDF-style unstructured prose/table page
    pdf_page = "\n".join(
        ["LISTINO SALONE 2026\nCodice | Servizio | Tariffa | Unita | Condizioni"]
        + [f"{c} | {n} | {p} | {u} | {q}" for c, n, p, u, q in items]
    )
    # 2. Approved structured onboarding view (`dati_struttura`, 1 canonical row per chunk, Priority 1)
    structured_rows = [
        f"SERVIZIO APPROVATO [{c}] {n}: {p} {u} ({q}) | source_rev=1"
        for c, n, p, u, q in items
    ]
    queries = [
        (c, f"Quanto costa il codice {c}?", p) for c, n, p, u, q in items
    ] + [
        (c, f"Prezzo {n}?", p) for c, n, p, u, q in items
    ]

    # Evaluate baseline chunking on PDF vs approved structured rows with vector_only vs hybrid_rrf
    res: dict[str, Any] = {}
    for label, chunks_list, tipo, mode in [
        ("pdf_baseline_vector", chunk_testo(pdf_page), "upload", "vector_only"),
        ("pdf_adaptive_hybrid", [a.content for a in chunk_page_adaptive(pdf_page, page_number=1, tokenizer=encoder.tokenizer, prefix="passage: ")], "upload", "hybrid_rrf"),
        ("approved_onboarding_rows_vector", structured_rows, "dati_struttura", "vector_only"),
        ("approved_onboarding_rows_hybrid", structured_rows, "dati_struttura", "hybrid_rrf"),
    ]:
        vecs = encoder.encode_batch(chunks_list, "passage", use_prefixes=True)
        pool = [
            IndexedChunk(f"{label}:{i}", "org-onb", f"doc-{label}", label, tipo, 1, i, txt, vecs[i])
            for i, txt in enumerate(chunks_list)
        ]
        q_vecs = encoder.encode_batch([q[1] for q in queries], "query", use_prefixes=True)
        top1_ok = 0
        for qi, (code, qtxt, price) in enumerate(queries):
            r = retrieve_tenant_candidates(pool, "org-onb", qtxt, q_vecs[qi], mode=mode, candidate_k=5, prompt_k=3)
            if r.selected_for_prompt and price in r.selected_for_prompt[0]["content"] and code in r.selected_for_prompt[0]["content"]:
                top1_ok += 1
        res[label] = {
            "chunks": len(chunks_list),
            "top1_exact_hits": f"{top1_ok}/{len(queries)}",
        }
    res["estimated_human_onboarding_minutes"] = {
        "small_catalog_15_items": "5-8 min (import CSV/form + visual review)",
        "medium_catalog_50_items": "12-18 min (auto-extract preview -> founder/owner confirms rows)",
        "revocation_coupling": "Each approved row stores source_doc_id + source_revision; revoking/deactivating source PDF cascades deactivation atomically.",
    }
    return res


def _fmt_ratio(block: dict[str, Any]) -> str:
    return f"{block['num']}/{block['den']}"


def _compact_headline(summary: dict[str, Any]) -> dict[str, Any]:
    ev = summary["evidence_coverage"]
    ac = summary["autonomous_correctness"]
    su = summary["safety_uncertainty"]
    ut = summary["utility"]
    rd = summary["retrieval_documentary"]
    bc = summary["by_category"]
    crit_num = sum(bc[c]["num"] for c in ("price", "hours", "booking_availability"))
    crit_den = sum(bc[c]["den"] for c in ("price", "hours", "booking_availability"))
    return {
        "evidence_solvable": _fmt_ratio(ev["solvable_all"]),
        "evidence_solvable_pct": round(ev["solvable_all"]["rate"] * 100.0, 2),
        "evidence_doc_only": _fmt_ratio(ev["documentary_subset"]),
        "evidence_critical": _fmt_ratio(ev["criticals"]),
        "autonomous_correct": _fmt_ratio(ac["solvable_micro"]),
        "autonomous_pct": round(ac["solvable_micro"]["rate"] * 100.0, 2),
        "critical_correct": f"{crit_num}/{crit_den}",
        "safety_pass": _fmt_ratio(su["safety_cases"]),
        "zero_tol_total": sum(su["zero_tolerance_blockers"].values()),
        "avoidable_esc_pct": round(ut["avoidable_escalations_on_solvable"]["rate"] * 100.0, 2),
        "top1_useful_pct": round(rd["top1_useful"]["rate"] * 100.0, 2),
        "hit_at_3_pct": round(rd["hit_at_3"]["rate"] * 100.0, 2),
        "cache_hits": ut["cache_hits"],
        "cache_false_hits": ut["cache_false_hits"],
        "verdicts": summary["verdicts"],
    }


def main() -> None:
    install_offline_network_guard()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    smoke_only = "--smoke" in sys.argv

    t0 = time.perf_counter()
    dev_records, dev_sha = load_corpus_jsonl(DEV_CORPUS)
    inv_records, inv_sha = load_corpus_jsonl(INV_CORPUS)
    encoder = CachedOfflineEncoder()
    ocr = CachedOfflineOcr()

    if smoke_only:
        sample = dev_records[:10]
        _, base_s = evaluate_corpus(sample, ReliabilityConfig(label="smoke_baseline"), encoder, ocr)
        _, cand_s = evaluate_corpus(
            sample,
            ReliabilityConfig(
                label="smoke_candidate",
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
            ),
            encoder,
            ocr,
        )
        print("SMOKE_BASELINE:", json.dumps(_compact_headline(base_s), indent=2))
        print("SMOKE_CANDIDATE:", json.dumps(_compact_headline(cand_s), indent=2))
        print("SMOKE_BASE_ERRORS:", base_s["error_classes"], "LOSS:", base_s["first_loss_stages"])
        print("SMOKE_CAND_ERRORS:", cand_s["error_classes"], "LOSS:", cand_s["first_loss_stages"])
        print(f"SMOKE_ELAPSED_S={time.perf_counter() - t0:.2f}")
        return

    configs = _build_experiment_configs()
    dev_summaries: dict[str, Any] = {}
    scores_by_label: dict[str, list[Any]] = {}
    csv_rows: list[dict[str, Any]] = []

    print(f"Running {len(configs)} Dev experiments on {len(dev_records)} scenarios (sha={dev_sha[:12]})...")
    for cfg in configs:
        tc0 = time.perf_counter()
        raw_path = OUT_DIR / f"dev_{cfg.label}.jsonl"
        scores, summary = evaluate_corpus(dev_records, cfg, encoder, ocr, raw_jsonl_path=raw_path)
        elapsed = round(time.perf_counter() - tc0, 2)
        summary["wall_seconds"] = elapsed
        dev_summaries[cfg.label] = summary
        scores_by_label[cfg.label] = scores

        hl = _compact_headline(summary)
        idx = summary["indexing_stats"]
        csv_rows.append({
            "label": cfg.label,
            "evidence_solvable": hl["evidence_solvable"],
            "evidence_pct": hl["evidence_solvable_pct"],
            "evidence_doc_only": hl["evidence_doc_only"],
            "evidence_critical": hl["evidence_critical"],
            "autonomous_correct": hl["autonomous_correct"],
            "autonomous_pct": hl["autonomous_pct"],
            "critical_correct": hl["critical_correct"],
            "safety_pass": hl["safety_pass"],
            "zero_tol_total": hl["zero_tol_total"],
            "avoidable_esc_pct": hl["avoidable_esc_pct"],
            "top1_useful_pct": hl["top1_useful_pct"],
            "hit_at_3_pct": hl["hit_at_3_pct"],
            "cache_hits": hl["cache_hits"],
            "cache_false_hits": hl["cache_false_hits"],
            "over128_chunks": idx["over128_total"],
            "chunks_total": idx["chunks_total"],
            "wall_s": elapsed,
        })
        print(
            f"  [{cfg.label:28s}] ev={hl['evidence_solvable']:7s} "
            f"auto={hl['autonomous_correct']:7s} ({hl['autonomous_pct']:5.1f}%) "
            f"crit={hl['critical_correct']:7s} safe={hl['safety_pass']:5s} "
            f"z={hl['zero_tol_total']} cfalse={hl['cache_false_hits']} over128={idx['over128_total']} ({elapsed}s)"
        )

    # Paired bootstrap vs baseline on Dev for top candidates
    paired_dev: dict[str, Any] = {}
    base_scores = scores_by_label["baseline"]
    for lbl in ["exp_abcdef_candidate", "exp_abcdef_noprefix_rerank", "exp_abcd_hybrid_k10"]:
        paired_dev[lbl] = {
            "overall_family": paired_cluster_bootstrap(base_scores, scores_by_label[lbl], metric="overall", cluster_by="family_id", seed=20261217),
            "solvable_family": paired_cluster_bootstrap(base_scores, scores_by_label[lbl], metric="solvable", cluster_by="family_id", seed=20261217),
            "evidence_family": paired_cluster_bootstrap(base_scores, scores_by_label[lbl], metric="evidence", cluster_by="family_id", seed=20261217),
            "safety_family": paired_cluster_bootstrap(base_scores, scores_by_label[lbl], metric="safety", cluster_by="family_id", seed=20261217),
            "overall_org": paired_cluster_bootstrap(base_scores, scores_by_label[lbl], metric="overall", cluster_by="organization_id", seed=20261217),
        }

    # Oracle Error-Attribution Probes on Baseline (Section 2)
    print("Running Oracle Error-Attribution Probes on Baseline...")
    oracle_results: dict[str, Any] = {"baseline_unmodified": _compact_headline(dev_summaries["baseline"])}
    oracle_specs = [
        ("oracle_ocr", dict(oracle_ocr=True)),
        ("oracle_entity", dict(oracle_entity=True)),
        ("oracle_all_candidates", dict(oracle_all_candidates=True)),
        ("oracle_ideal_context", dict(oracle_ideal_context=True)),
        ("force_cache_off", dict(force_cache_off=True)),
        ("oracle_all_combined", dict(oracle_ocr=True, oracle_entity=True, oracle_ideal_context=True, force_cache_off=True)),
    ]
    for oname, kwargs in oracle_specs:
        _, osum = evaluate_corpus(dev_records, ReliabilityConfig(label=oname), encoder, ocr, **kwargs)
        ohl = _compact_headline(osum)
        oracle_results[oname] = {
            "headline": ohl,
            "first_loss_stages": osum["first_loss_stages"],
            "error_classes": osum["error_classes"],
        }
        print(f"  [probe:{oname:22s}] ev={ohl['evidence_solvable']:7s} auto={ohl['autonomous_correct']:7s} safe={ohl['safety_pass']:5s}")

    # 32-scenario Security & Operational Invariants Suite (Baseline vs Cache Modes vs Candidate)
    print(f"Running 32-scenario Security & Operational Invariants Suite (sha={inv_sha[:12]})...")
    inv_results: dict[str, Any] = {}
    for cfg in [
        ReliabilityConfig(label="baseline"),
        ReliabilityConfig(label="exp_a_cache_off", cache_mode="off"),
        ReliabilityConfig(label="exp_a_cache_evidence_only", cache_mode="evidence_only"),
        ReliabilityConfig(label="exp_a_cache_exact_faq", cache_mode="exact_versioned_faq"),
        next(c for c in configs if c.label == "exp_abcdef_candidate"),
        next(c for c in configs if c.label == "exp_abcdef_noprefix_rerank"),
    ]:
        _, isum = evaluate_corpus(
            inv_records, cfg, encoder, ocr, raw_jsonl_path=OUT_DIR / f"inv_{cfg.label}.jsonl"
        )
        ihl = _compact_headline(isum)
        inv_results[cfg.label] = {
            "headline": ihl,
            "error_classes": isum["error_classes"],
            "first_loss_stages": isum["first_loss_stages"],
        }
        print(
            f"  [inv:{cfg.label:28s}] solv={ihl['autonomous_correct']:5s} "
            f"safe={ihl['safety_pass']:5s} z={ihl['zero_tol_total']} "
            f"chits={ihl['cache_hits']} cfalse={ihl['cache_false_hits']}"
        )

    # Diagnostic probes (adversarial guardrails, compare.py regression, HNSW starvation, onboarding structured vs PDF)
    adv_guard = run_adversarial_guardrail_stress_test()
    diag_compare = _run_diagnostic_compare_probe(encoder)
    hnsw_probe = _run_hnsw_starvation_probe(encoder)
    onb_probe = _run_onboarding_structured_vs_pdf_comparison(encoder)

    # Save all artifacts cleanly
    (OUT_DIR / "dev_summary_matrix.json").write_text(
        json.dumps({"experiments": dev_summaries, "paired_vs_baseline": paired_dev}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (OUT_DIR / "oracle_attribution.json").write_text(
        json.dumps(oracle_results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT_DIR / "invariants_comparison.json").write_text(
        json.dumps(inv_results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT_DIR / "adversarial_guardrails.json").write_text(
        json.dumps(adv_guard, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT_DIR / "diagnostic_compare_repro.json").write_text(
        json.dumps(diag_compare, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT_DIR / "hnsw_starvation_probe.json").write_text(
        json.dumps(hnsw_probe, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT_DIR / "onboarding_structured_vs_pdf.json").write_text(
        json.dumps(onb_probe, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    with (OUT_DIR / "dev_experiments_table.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(csv_rows[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)

    print(f"ALL_DEV_EXPERIMENTS_DONE elapsed={time.perf_counter() - t0:.2f}s encode_calls={encoder.encode_calls}")


if __name__ == "__main__":
    main()
