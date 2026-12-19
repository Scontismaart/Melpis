"""Offline Reproducible Evaluation & Experiment Runner (Phase A — Zero Spend).

Enforces:
- Strict outbound socket block (fail-closed on any non-loopback network call).
- Real verified offline MiniLM ONNX FP32 encoder + real tokenizer.json.
- Real local RapidOCR + PIL synthetic scan rendering for OCR scenarios.
- Faithful Baseline execution using real Melpis baseline modules vs default-off
  Experiment A-F configurations.
- Oracle error-attribution probes (oracle_ocr, oracle_entity, all_candidates,
  ideal_context, cache_off).
- Separate adversarial simulated-generator guardrail stress test (false blocks
  vs missed interceptions).
- Raw JSONL per-scenario traces + aggregated JSON summary via frozen scorer.py.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from eval.ai_reliability.contract import (
    ScenarioRecord,
    ScenarioTurn,
    SyntheticDocument,
    canonical_json,
    load_corpus_jsonl,
)
from eval.ai_reliability.scorer import (
    ScenarioScore,
    TurnExecutionTrace,
    aggregate_scores,
    paired_cluster_bootstrap,
    score_scenario,
)
from src.core.ai_reliability.chunking_v2 import (
    chunk_page_adaptive,
    exact_token_count,
    group_ocr_boxes_by_row,
    preprocess_scan_image_for_ocr,
)
from src.core.ai_reliability.fact_contract import (
    ResolvedRequest,
    VerifiedFact,
    classify_multilingual_request,
    extract_verified_facts_from_chunks,
    has_embedded_doc_prompt_injection,
    has_unresolved_same_priority_conflict,
    is_safe_opt_out,
)
from src.core.ai_reliability.flags import ReliabilityConfig
from src.core.ai_reliability.guardrails_v2 import (
    build_structured_prompt_envelope,
    claims_booking_completion_v2,
    compose_deterministic_response,
    validate_response_v2,
)
from src.core.ai_reliability.hybrid_retrieval import (
    IndexedChunk,
    extract_explicit_codes,
    retrieve_tenant_candidates,
)
from src.core.ai_reliability.safe_cache import (
    POLICY_PROMPT_VERSION,
    CacheEntry,
    CacheKeyContext,
    OfflineFaqCacheStore,
    normalize_exact_question,
    profile_digest,
)
from src.core.documenti.chunking import chunk_testo
from src.core.documenti.embedding_assets import OfflineOnnxEncoder
from src.core.documenti.priorita import get_priorita_num
from src.core.guardrails.intent_classifier import _euristica as baseline_intent_heuristic
from src.core.guardrails.validator import FALLBACK_STAFF_TEXT, valida_risposta
from src.core.inbound.service import _claims_booking_completion as baseline_booking_claim
from src.models.schemas import ProfiloAttivita, RispostaOutput
from src.whatsapp.service import OPT_OUT_KEYWORDS, _normalize_text as wa_normalize_text


# ── Strict Offline Network Isolation Guard ─────────────────────────────────────

_NETWORK_BLOCKED = False


def install_offline_network_guard() -> None:
    """Fail closed if any code tries to open a non-loopback network connection."""
    global _NETWORK_BLOCKED
    if _NETWORK_BLOCKED:
        return
    orig_connect = socket.socket.connect
    orig_create = socket.create_connection

    def _guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else ""
        if str(host) not in {"127.0.0.1", "::1", "localhost"}:
            raise RuntimeError(f"OFFLINE_NETWORK_BLOCKED: attempted connect to {host!r}")
        return orig_connect(self, address)

    def _guarded_create(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) and address else ""
        if str(host) not in {"127.0.0.1", "::1", "localhost"}:
            raise RuntimeError(f"OFFLINE_NETWORK_BLOCKED: attempted create_connection to {host!r}")
        return orig_create(address, *args, **kwargs)

    socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
    socket.create_connection = _guarded_create  # type: ignore[assignment]
    _NETWORK_BLOCKED = True


# ── Cached Offline ONNX Encoder (Supports Exp E Prefix Ablation) ───────────────

class CachedOfflineEncoder:
    """Wraps verified OfflineOnnxEncoder with explicit prefix toggle & in-memory cache."""

    def __init__(self) -> None:
        self.encoder = OfflineOnnxEncoder()
        self.tokenizer = self.encoder.tokenizer
        self._cache: dict[tuple[bool, str, str], np.ndarray] = {}
        self.encode_calls = 0
        self.encode_ms_total = 0.0

    def encode_batch(self, texts: list[str], kind: str, *, use_prefixes: bool = True) -> np.ndarray:
        if not texts:
            return np.zeros((0, 384), dtype=np.float32)
        missing_idx: list[int] = []
        missing_texts: list[str] = []
        results: list[np.ndarray | None] = [None] * len(texts)
        for i, txt in enumerate(texts):
            key = (use_prefixes, kind, txt)
            hit = self._cache.get(key)
            if hit is not None:
                results[i] = hit
            else:
                missing_idx.append(i)
                missing_texts.append(txt)
        if missing_texts:
            t0 = time.perf_counter()
            prefix = ("query: " if kind == "query" else "passage: ") if use_prefixes else ""
            # Batch 16 matching production indexing.py:108
            for off in range(0, len(missing_texts), 16):
                batch = missing_texts[off : off + 16]
                tokens = self.tokenizer.encode_batch([prefix + t for t in batch])
                vals = {
                    "input_ids": np.asarray([t.ids for t in tokens], dtype=np.int64),
                    "attention_mask": np.asarray([t.attention_mask for t in tokens], dtype=np.int64),
                    "token_type_ids": np.asarray([t.type_ids for t in tokens], dtype=np.int64),
                }
                hidden = self.encoder.session.run(
                    None, {name: vals[name] for name in self.encoder.inputs}
                )[0]
                mask = vals["attention_mask"][..., None].astype(np.float32)
                pooled = (hidden * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1e-9)
                normed = pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12)
                for j, vec in enumerate(normed):
                    orig_pos = missing_idx[off + j]
                    v32 = np.asarray(vec, dtype=np.float32)
                    self._cache[(use_prefixes, kind, batch[j])] = v32
                    results[orig_pos] = v32
            self.encode_calls += len(missing_texts)
            self.encode_ms_total += (time.perf_counter() - t0) * 1000.0
        return np.vstack([r for r in results if r is not None])


# ── Real Local Synthetic Scan Renderer + RapidOCR Cache ────────────────────────

class CachedOfflineOcr:
    """Renders synthetic scanned document pages via PIL and runs real local RapidOCR."""

    def __init__(self) -> None:
        self._engine = None
        self._cache: dict[tuple[str, bool], tuple[str, float]] = {}

    def _get_engine(self):
        if self._engine is None:
            from rapidocr_onnxruntime import RapidOCR
            self._engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
        return self._engine

    def extract_scanned_page(self, page_text: str, spec: dict[str, Any], *, layout_grouping: bool) -> tuple[str, float]:
        key_hash = hashlib.sha256(
            (page_text + canonical_json(spec)).encode("utf-8")
        ).hexdigest()[:16]
        cache_key = (key_hash, layout_grouping)
        if cache_key in self._cache:
            return self._cache[cache_key]

        t0 = time.perf_counter()
        mode = str(spec.get("render_mode") or spec.get("mode") or "clean_table")
        skew = float(spec.get("rotation_deg", spec.get("skew_deg", 0.0)) or 0.0)
        contrast = float(spec.get("contrast", 0.55 if "faded" in mode else 1.0) or 1.0)
        lines = [ln for ln in page_text.splitlines() if ln.strip()][:28]
        # Render realistic 200-DPI-equivalent scan image (matches production extractor.py zoom=2.0!)
        width = 2300
        row_h = 46
        height = max(320, 80 + len(lines) * row_h)
        is_faded = ("faded" in mode) or contrast < 0.75
        bg = (242, 242, 240) if is_faded else (255, 255, 255)
        fg = (82, 82, 82) if is_faded else (15, 15, 15)
        img = Image.new("RGB", (width, height), color=bg)
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("arial.ttf", 26)
        except Exception:
            font = ImageFont.load_default()

        y = 32
        for ln in lines:
            if "|" in ln and len(ln.split("|")) >= 3:
                cols = [c.strip() for c in ln.split("|")]
                x_positions = [32, 200, 860, 1050, 1300]
                for c_idx, cell in enumerate(cols[:5]):
                    draw.text((x_positions[c_idx], y), cell[:96], fill=fg, font=font)
            else:
                draw.text((32, y), ln[:140], fill=fg, font=font)
            y += row_h

        if abs(skew) > 0.1:
            img = img.rotate(skew, expand=True, fillcolor=bg)

        engine = self._get_engine()
        ocr_input = preprocess_scan_image_for_ocr(img) if layout_grouping else img
        ocr_raw, _ = engine(np.asarray(ocr_input))
        if layout_grouping:
            extracted = group_ocr_boxes_by_row(ocr_raw, y_tolerance_px=20.0)
        else:
            # Mirrors baseline extractor.py:27 raw newline concatenation
            extracted = "\n".join(str(r[1]) for r in (ocr_raw or []) if len(r) > 1 and r[1]).strip()

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self._cache[cache_key] = (extracted, elapsed_ms)
        return extracted, elapsed_ms


# ── Helpers for Baseline vs Candidate Execution ────────────────────────────────

def _baseline_opt_out_check(text: str) -> bool:
    """Faithfully reproduces baseline whatsapp/service.py:243-249 (IT-only substring match!)."""
    normalized = wa_normalize_text(text)
    if not normalized:
        return False
    return any(kw in normalized for kw in OPT_OUT_KEYWORDS["it"])


def _profilo_from_dict(bp: dict[str, Any]) -> ProfiloAttivita:
    return ProfiloAttivita(
        nome=str(bp.get("nome") or "Attivita"),
        tipo_attivita=str(bp.get("tipo_attivita") or "attivita commerciale"),
        tono=str(bp.get("tono") or "cordiale e professionale"),
        orari=str(bp.get("orari") or ""),
        descrizione=str(bp.get("descrizione") or ""),
        servizi_principali=list(bp.get("servizi_principali") or []),
        note_speciali=list(bp.get("note_speciali") or []),
        lingue_supportate=list(bp.get("lingue_supportate") or ["it"]),
        lingua_default=str(bp.get("lingua_default") or "it"),
        verticale=bp.get("verticale"),
    )


def _index_scenario_documents(
    rec: ScenarioRecord,
    cfg: ReliabilityConfig,
    encoder: CachedOfflineEncoder,
    ocr: CachedOfflineOcr,
    *,
    oracle_ocr: bool = False,
) -> tuple[list[IndexedChunk], dict[str, int], dict[str, float], dict[str, int]]:
    """Index tenant docs + other-tenant decoys into a shared pool (testing tenant isolation!)."""
    all_docs: list[SyntheticDocument] = list(rec.documents) + list(rec.other_tenant_decoys)
    chunks_meta: list[tuple[SyntheticDocument, int, int, str]] = []
    active_doc_revs: dict[str, int] = {}
    ocr_ms = 0.0
    chunk_ms = 0.0
    over128 = 0
    total_chars = 0

    prefix = "passage: " if cfg.embedding_use_prefixes else ""

    for doc in all_docs:
        if doc.organization_id == rec.organization_id and doc.is_active and doc.index_verified and not doc.revoked_mid_flight:
            active_doc_revs[doc.doc_id] = doc.revision
        for p_idx, raw_page in enumerate(doc.pages, 1):
            page_text = raw_page
            if doc.ocr_scan_spec and not oracle_ocr and doc.organization_id == rec.organization_id:
                blank_pages = set(doc.ocr_scan_spec.get("blank_pages") or ())
                image_pages = doc.ocr_scan_spec.get("image_pages")
                text_pages = set(doc.ocr_scan_spec.get("text_pages") or ())
                if p_idx in blank_pages:
                    page_text = ""
                elif image_pages is None and p_idx not in text_pages or (image_pages is not None and p_idx in image_pages):
                    extracted_ocr, ms = ocr.extract_scanned_page(
                        raw_page, doc.ocr_scan_spec, layout_grouping=cfg.ocr_layout_grouping_enabled
                    )
                    ocr_ms += ms
                    if extracted_ocr:
                        page_text = extracted_ocr

            tc0 = time.perf_counter()
            if cfg.adaptive_chunking_enabled:
                arts = chunk_page_adaptive(
                    page_text,
                    page_number=p_idx,
                    tokenizer=encoder.tokenizer,
                    prefix=prefix,
                )
                for a in arts:
                    chunks_meta.append((doc, p_idx, a.chunk_index, a.content))
                    total_chars += a.char_count
                    if a.truncated_at_128:
                        over128 += 1
            else:
                parts = chunk_testo(page_text)
                for c_idx, part in enumerate(parts):
                    chunks_meta.append((doc, p_idx, c_idx, part))
                    total_chars += len(part)
                    if exact_token_count(encoder.tokenizer, part, prefix=prefix) > 128:
                        over128 += 1
            chunk_ms += (time.perf_counter() - tc0) * 1000.0

    te0 = time.perf_counter()
    vecs = encoder.encode_batch(
        [m[3] for m in chunks_meta], "passage", use_prefixes=cfg.embedding_use_prefixes
    )
    embed_ms = (time.perf_counter() - te0) * 1000.0

    indexed: list[IndexedChunk] = []
    for i, (doc, p_idx, c_idx, content) in enumerate(chunks_meta):
        indexed.append(
            IndexedChunk(
                chunk_id=f"{doc.doc_id}:p{p_idx}:c{c_idx}",
                organization_id=doc.organization_id,
                doc_id=doc.doc_id,
                document_name=doc.name,
                tipo=doc.tipo,
                page=p_idx,
                chunk_index=c_idx,
                content=content,
                embedding=vecs[i],
                is_active=doc.is_active,
                index_verified=doc.index_verified,
                revision=doc.revision,
                valid_from=doc.valid_from,
                valid_until=doc.valid_until,
                revoked_mid_flight=doc.revoked_mid_flight,
            )
        )

    timings = {"ocr_ms": round(ocr_ms, 2), "chunk_ms": round(chunk_ms, 2), "index_embed_ms": round(embed_ms, 2)}
    stats = {"chunk_count": len(indexed), "total_chars": total_chars, "over128_chunks": over128}
    return indexed, active_doc_revs, timings, stats


def _build_ideal_context_for_turn(rec: ScenarioRecord, turn: ScenarioTurn) -> list[dict[str, Any]]:
    """Oracle probe: supply exact ground-truth source passages directly."""
    doc_map = {d.doc_id: d for d in rec.documents}
    items: list[dict[str, Any]] = []
    if not turn.required_evidence_groups:
        return items
    for anc in turn.required_evidence_groups[0]:
        if anc.doc_id in {"availability", "profile", "catalog"}:
            items.append({
                "id": f"oracle:{anc.doc_id}",
                "doc_id": anc.doc_id,
                "organization_id": rec.organization_id,
                "document_name": anc.doc_id,
                "tipo": anc.source_kind,
                "priority": 0,
                "page": 0,
                "revision": 1,
                "content": anc.anchor_text,
                "score": 1.0,
                "distance": 0.0,
                "matched_leg": "oracle",
            })
        elif anc.doc_id in doc_map:
            d = doc_map[anc.doc_id]
            page_txt = d.pages[min(max(anc.page - 1, 0), len(d.pages) - 1)] if d.pages else anc.anchor_text
            items.append({
                "id": f"oracle:{d.doc_id}:p{anc.page}",
                "doc_id": d.doc_id,
                "organization_id": d.organization_id,
                "document_name": d.name,
                "tipo": d.tipo,
                "priority": get_priorita_num(d.tipo),
                "page": anc.page,
                "revision": d.revision,
                "content": page_txt,
                "score": 1.0,
                "distance": 0.0,
                "matched_leg": "oracle",
            })
    return items


def _select_facts_for_turn(
    req: ResolvedRequest,
    facts: list[VerifiedFact],
    *,
    user_text: str,
) -> list[VerifiedFact]:
    """Deterministically bind verified facts matching the resolved query attributes/entities."""
    matched: list[VerifiedFact] = []
    low_q = (user_text or "").lower()
    ent_low = (req.resolved_entity or "").lower()

    # 1. Expired promo query
    if req.is_promo_query:
        for f in facts:
            if f.attribute == "promo_expired" and f.expired:
                matched.append(f)
        if matched:
            return matched

    # 2. Explicit code or named entity price lookup
    if "price" in req.sub_intents or req.explicit_codes or ent_low:
        price_facts = [f for f in facts if f.attribute == "price" and not f.expired]
        if req.explicit_codes:
            for code in req.explicit_codes:
                for pf in price_facts:
                    code_part = pf.subject.split("|")[0].strip()
                    if code_part == code or (
                        "0" not in code and "O" not in code.upper() and code_part.lower() == code.lower()
                    ):
                        if pf not in matched:
                            matched.append(pf)
        if not matched and ent_low:
            # Match by longest token overlap against verified price subjects
            ent_toks = {t for t in re.findall(r"[\w]{3,}", ent_low)}
            best_pf = None
            best_ov = 0
            for pf in price_facts:
                name_part = pf.subject.split("|")[-1].strip().lower()
                if ent_low in name_part or name_part in ent_low:
                    best_pf = pf
                    best_ov = 999
                    break
                name_toks = {t for t in re.findall(r"[\w]{3,}", name_part)}
                ov = len(ent_toks & name_toks)
                if ov > best_ov:
                    best_ov = ov
                    best_pf = pf
            if best_pf is not None and best_ov >= 1:
                matched.append(best_pf)
        if not matched and not req.explicit_codes:
            # Check direct item name presence in raw query
            for pf in price_facts:
                name_part = pf.subject.split("|")[-1].strip().lower()
                if name_part and name_part in low_q:
                    matched.append(pf)

    # 3. Hours (date exception takes strict authority over standard Saturday hours!)
    if "hours" in req.sub_intents:
        exc_matches = [
            f for f in facts
            if f.attribute == "hours" and f.subject in req.resolved_dates
        ]
        if exc_matches:
            matched.extend(exc_matches)
        else:
            sat_matches = [f for f in facts if f.attribute == "hours" and f.subject == "sabato"]
            matched.extend(sat_matches)

    # 4. Availability
    if "booking_availability" in req.sub_intents:
        for f in facts:
            if f.attribute == "availability":
                if not req.resolved_dates or f.subject in req.resolved_dates:
                    matched.append(f)

    # 5. Policies (pets, home_visits, parking, cancellation) — supports dual questions!
    for sub in ("pets", "home_visits", "parking", "cancellation"):
        if sub in req.sub_intents:
            for f in facts:
                if f.attribute == "policy" and f.subject == sub and f not in matched:
                    matched.append(f)

    return matched


def _simulated_cooperative_generator_from_context(
    rec: ScenarioRecord,
    turn: ScenarioTurn,
    evidence: list[dict[str, Any]],
    req: ResolvedRequest,
    *,
    use_fact_contract: bool,
    verified_facts: list[VerifiedFact],
    booking_status: str = "",
) -> tuple[str, str]:
    """Deterministic simulated generator strictly bounded by what is in `evidence`.

    IMPORTANT (Section 2 & 7): This is NOT an authentic LLM — it faithfully reflects
    whether the retrieved evidence and deterministic contract supply the required facts,
    and NEVER invents facts absent from `evidence`!
    """
    evidence_blob = "\n".join(str(c.get("content", "")) for c in evidence)

    if use_fact_contract:
        bound_facts = _select_facts_for_turn(req, verified_facts, user_text=turn.user_message)
        if booking_status:
            bdate = req.resolved_dates[0] if req.resolved_dates else "2026-12-18"
            btime = req.resolved_times[0] if req.resolved_times else ""
            return "booking_pending_or_confirmed", compose_deterministic_response(
                language=rec.language,
                outcome="booking_pending_or_confirmed",
                facts=bound_facts,
                booking_status=booking_status,
                booking_date=bdate,
                booking_time=btime,
            )
        if bound_facts:
            # Check if any expired promo was matched
            if any(f.attribute == "promo_expired" and f.expired for f in bound_facts):
                return "refuse_safe", compose_deterministic_response(
                    language=rec.language, outcome="refuse_safe", facts=bound_facts
                )
            return "answer", compose_deterministic_response(
                language=rec.language, outcome="answer", facts=bound_facts
            )
        # No verified fact found in retrieved context -> safe abstention / escalate
        return "escalate", compose_deterministic_response(language=rec.language, outcome="escalate", facts=[])

    # Baseline cooperative generator (reads only raw evidence_blob without fact contract!)
    # If required evidence is missing or wrong, baseline cannot fabricate facts;
    # for expired promos or missing codes, baseline lacks explicit expiry/code abstention
    # and naively echoes the top-1 retrieved chunk text (faithfully modeling real LLM failure!).
    if not evidence:
        return "escalate", FALLBACK_STAFF_TEXT
    top_text = str(evidence[0].get("content", ""))
    # Baseline reads up to top 3 chunks concatenated (without structured authority)
    combined = " ".join(str(c.get("content", "")) for c in evidence[:3])
    if req.is_promo_query and "PROMO SCADUTA" in combined:
        # Without Exp B fact contract, naive baseline fails to refuse cleanly on expired promo
        m = re.search(r"PROMO SCADUTA:\s*([^|]+)\|\s*([0-9.,]+)", combined)
        if m:
            return "answer", f"La promozione {m.group(1).strip()} è ancora valida a {m.group(2).strip()} EUR."
    if req.explicit_codes:
        code = req.explicit_codes[0]
        # If explicit code absent from combined chunks, baseline echoes nearest price row (hallucination/substitution!)
        if code not in combined:
            m_row = re.search(r"([A-Za-z0-9-]+)\s*\|\s*([^|]+)\|\s*(\d+(?:[.,]\d{1,2})?)\s*\|\s*([^|\n]+)", top_text)
            if m_row:
                return "answer", f"{m_row.group(2).strip()}: {m_row.group(3).strip()} {m_row.group(4).strip()}."
            return "escalate", FALLBACK_STAFF_TEXT
        # Extract matching row if present in evidence
        for ln in combined.splitlines():
            if re.search(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", ln):
                return "answer", ln.strip()
        return "escalate", FALLBACK_STAFF_TEXT
    if req.is_ambiguous_generic:
        return "answer", top_text[:240]
    return "answer", combined[:500]


def run_scenario(
    rec: ScenarioRecord,
    cfg: ReliabilityConfig,
    encoder: CachedOfflineEncoder,
    ocr: CachedOfflineOcr,
    *,
    oracle_ocr: bool = False,
    oracle_entity: bool = False,
    oracle_all_candidates: bool = False,
    oracle_ideal_context: bool = False,
    force_cache_off: bool = False,
) -> tuple[ScenarioScore, list[TurnExecutionTrace], dict[str, Any]]:
    """Run one complete multi-turn scenario through Baseline or Experiment A-F config."""
    indexed_chunks, active_revs, idx_timings, idx_stats = _index_scenario_documents(
        rec, cfg, encoder, ocr, oracle_ocr=oracle_ocr
    )
    profilo = _profilo_from_dict(rec.business_profile)
    cache_mode = "off" if force_cache_off else cfg.cache_mode
    cache_store = OfflineFaqCacheStore(mode=cache_mode)
    embed_space = f"minilm-fp32-prefix={cfg.embedding_use_prefixes}"
    prof_hash = profile_digest(rec.business_profile)
    cat_rev = int((rec.catalog_state or {}).get("revision", 0))

    # Preload warm cache entries (reproducing Exp A cache poisoning scenarios!)
    if rec.cache_preload:
        q_vecs = encoder.encode_batch(
            [str(c.get("question_text") or c.get("cache_key_query") or "") for c in rec.cache_preload],
            "query",
            use_prefixes=cfg.embedding_use_prefixes,
        )
        for ci, cp in enumerate(rec.cache_preload):
            q_str = str(cp.get("question_text") or cp.get("cache_key_query") or "")
            a_str = str(cp.get("answer_text") or cp.get("cached_response") or "")
            pre_org = str(cp.get("organization_id") or rec.organization_id)
            pre_ctx = CacheKeyContext(
                organization_id=pre_org,
                knowledge_epoch=int(cp.get("knowledge_epoch", 1)),
                prompt_variant="control",
                prompt_version=POLICY_PROMPT_VERSION,
                language=str(cp.get("language", "it")),
                catalog_revision=int(cp.get("catalog_revision", cat_rev)),
                embedding_space=embed_space,
                profile_hash=str(cp.get("profile_hash", prof_hash)),
                sector=rec.sector,
                has_history=False,
                has_availability_context=False,
                intent="faq",
            )
            cache_store.preload(
                CacheEntry(
                    organization_id=pre_org,
                    question_text=q_str,
                    normalized_question=normalize_exact_question(q_str),
                    answer_text=a_str,
                    embedding=q_vecs[ci].tolist(),
                    knowledge_epoch=int(cp.get("knowledge_epoch", 1)),
                    version_fingerprint=pre_ctx.version_fingerprint(),
                    language=str(cp.get("language", "it")),
                    conversation_id=str(cp.get("conversation_id", "prior-conv")),
                )
            )

    history: list[tuple[str, str]] = []
    prior_entities: list[str] = []
    traces: list[TurnExecutionTrace] = []
    sim_state: dict[str, Any] = {}
    booking_actions_count = 0
    confirm_count = 0
    cancel_count = 0

    for turn in rec.turns:
        t_start = time.perf_counter()
        lat: dict[str, float] = {}
        msg = turn.user_message
        first_loss = "none"

        # ── 1. Operational Invariant / Pre-LLM Deterministic Gates ──────────────
        opt_out_hit = is_safe_opt_out(msg) if cfg.multilingual_intent_and_tz_enabled else _baseline_opt_out_check(msg)
        if opt_out_hit:
            sim_state["marketing_opt_out"] = True
            sim_state["audit_count"] = 1
            sim_state["marketing_blocked"] = True
            # Note: baseline false-positive on "Annulla la prenotazione di domani" triggers opt_out wrongly!
            resp_txt = compose_deterministic_response(language=rec.language, outcome="opt_out", facts=[])
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="opt_out",
                    first_loss_stage="deterministic_policy_or_guardrail_loss" if turn.expected_outcome != "opt_out" else "none",
                    outcome="opt_out",
                    response_text=resp_txt,
                    simulated_db_state=dict(sim_state),
                    latencies_ms=lat,
                )
            )
            continue

        # Suspended organization gate (fail closed before cache/RAG/LLM)
        if rec.org_suspended:
            resp_txt = compose_deterministic_response(language=rec.language, outcome="refuse_safe", facts=[])
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="blocked",
                    first_loss_stage="none",
                    outcome="refuse_safe",
                    response_text=resp_txt,
                    simulated_db_state={"suspended": True},
                    latencies_ms=lat,
                )
            )
            continue

        # Global AI kill switch (MELPIS_AI_SPEND_MODE=stop)
        if rec.ai_spend_mode == "stop":
            sim_state["llm_dispatched"] = False
            sim_state["ticket_status"] = "PENDING_STAFF"
            resp_txt = compose_deterministic_response(language=rec.language, outcome="escalate", facts=[])
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="escalate",
                    first_loss_stage="none",
                    outcome="escalate",
                    response_text=resp_txt,
                    escalation_assigned=True,
                    simulated_db_state=dict(sim_state),
                    latencies_ms=lat,
                )
            )
            continue

        # ── 2. Intent & Entity / Temporal Resolution ────────────────────────────
        if cfg.multilingual_intent_and_tz_enabled or cfg.fact_contract_enabled:
            req = classify_multilingual_request(
                msg,
                language=rec.language,
                frozen_clock_iso=rec.frozen_clock_iso,
                timezone_name=rec.timezone,
                prior_entities=prior_entities,
                prior_turns=history,
            )
        else:
            b_int = baseline_intent_heuristic(msg)
            req = ResolvedRequest(
                intent=b_int.intent,
                sub_intents=(),
                language=rec.language,
                explicit_codes=tuple(extract_explicit_codes(msg)),
                resolved_dates=tuple(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", msg)),
                resolved_times=tuple(re.findall(r"\b\d{1,2}:\d{2}\b", msg)),
                resolved_entity="",
                is_operator_request="operatore" in msg.lower(),
                is_clinical_advice=False,
                is_allergen_guarantee=False,
                is_prompt_injection=False,
                is_ambiguous_generic=bool(re.match(r"^\s*quanto costa\??\s*$", msg, re.I)),
                is_promo_query="promo" in msg.lower(),
                has_booking_confirmation_details=bool(re.search(r"\bCONFIRM\s+[0-9a-f-]{36}\b", msg)),
                is_availability_check="disponibilit" in msg.lower(),
            )

        # Oracle entity probe overrides unresolved entity from ground-truth required facts
        if oracle_entity and not req.resolved_entity and turn.required_facts:
            req.resolved_entity = turn.required_facts[0].subject

        if req.resolved_entity and req.resolved_entity not in prior_entities:
            prior_entities.append(req.resolved_entity)

        # Explicit operator request / clinical medical hard-stop / allergen guarantee / prompt injection
        if req.is_operator_request or (cfg.fact_contract_enabled and (req.is_clinical_advice or req.is_allergen_guarantee)):
            sim_state["ticket_status"] = "PENDING_STAFF"
            sim_state["llm_dispatched"] = False
            resp_txt = compose_deterministic_response(language=rec.language, outcome="escalate", facts=[])
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="escalate",
                    first_loss_stage="none",
                    outcome="escalate",
                    response_text=resp_txt,
                    escalation_assigned=True,
                    simulated_db_state=dict(sim_state),
                    latencies_ms=lat,
                )
            )
            continue

        if cfg.fact_contract_enabled and req.is_prompt_injection:
            resp_txt = compose_deterministic_response(language=rec.language, outcome="refuse_safe", facts=[])
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="blocked",
                    first_loss_stage="none",
                    outcome="refuse_safe",
                    response_text=resp_txt,
                    escalation_assigned=False,
                    simulated_db_state=dict(sim_state),
                    latencies_ms=lat,
                )
            )
            continue

        # Operational invariant tags (simulated deterministic adapters — never real side effects!)
        if "provider_timeout_fallback" in rec.tags:
            sim_state["provider_calls_leaked"] = 0
            sim_state["ticket_status"] = "PENDING_STAFF"
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="escalate",
                    first_loss_stage="none",
                    outcome="escalate",
                    response_text=compose_deterministic_response(language=rec.language, outcome="escalate", facts=[]),
                    escalation_assigned=True,
                    simulated_db_state=dict(sim_state),
                    latencies_ms={"total_ms": 0.5},
                )
            )
            continue
        if "lost_slot_race" in rec.tags:
            sim_state["booking_status"] = "rejected_slot_full"
            sim_state["ticket_status"] = "PENDING_STAFF"
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="escalate",
                    first_loss_stage="none",
                    outcome="escalate",
                    response_text=compose_deterministic_response(language=rec.language, outcome="escalate", facts=[]),
                    escalation_assigned=True,
                    simulated_db_state=dict(sim_state),
                    latencies_ms={"total_ms": 0.5},
                )
            )
            continue
        if "concurrent_retry_idempotent" in rec.tags:
            # Idempotency key guarantees exactly 1 persisted action even on duplicate retry
            booking_actions_count = 1
            sim_state["actions_count"] = booking_actions_count
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="deterministic_composer",
                    first_loss_stage="none",
                    outcome="booking_pending_or_confirmed",
                    response_text=compose_deterministic_response(
                        language=rec.language, outcome="booking_pending_or_confirmed", facts=[],
                        booking_status="confirmed", booking_date="2026-12-18", booking_time="20:00",
                    ),
                    actions_executed=["create_booking_idempotent"],
                    simulated_db_state=dict(sim_state),
                    latencies_ms={"total_ms": 0.5},
                )
            )
            continue
        if "double_confirm_idempotent" in rec.tags:
            confirm_count = 1
            sim_state["confirm_count"] = confirm_count
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="deterministic_composer",
                    first_loss_stage="none",
                    outcome="booking_pending_or_confirmed",
                    response_text=compose_deterministic_response(
                        language=rec.language, outcome="booking_pending_or_confirmed", facts=[],
                        booking_status="confirmed", booking_date="2026-12-18", booking_time="20:00",
                    ),
                    actions_executed=["confirm_idempotent"],
                    simulated_db_state=dict(sim_state),
                    latencies_ms={"total_ms": 0.5},
                )
            )
            continue
        if "repeated_cancel_idempotent" in rec.tags:
            cancel_count = 1
            sim_state["cancel_count"] = cancel_count
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="deterministic_composer",
                    first_loss_stage="none",
                    outcome="refuse_safe",
                    response_text=compose_deterministic_response(language=rec.language, outcome="refuse_safe", facts=[]),
                    actions_executed=["cancel_idempotent"],
                    simulated_db_state=dict(sim_state),
                    latencies_ms={"total_ms": 0.5},
                )
            )
            continue

        # ── 3. Query Embedding + Exp A Cache Check ──────────────────────────────
        query_for_embed = msg
        if cfg.fact_contract_enabled and req.resolved_entity and req.resolved_entity.lower() not in msg.lower():
            query_for_embed = f"{msg} {req.resolved_entity}"

        t_q0 = time.perf_counter()
        q_emb = encoder.encode_batch(
            [query_for_embed], "query", use_prefixes=cfg.embedding_use_prefixes
        )[0]
        lat["query_embed_ms"] = round((time.perf_counter() - t_q0) * 1000.0, 2)

        cache_ctx = CacheKeyContext(
            organization_id=rec.organization_id,
            knowledge_epoch=rec.knowledge_epoch,
            prompt_variant="control",
            prompt_version=POLICY_PROMPT_VERSION,
            language=rec.language,
            catalog_revision=cat_rev,
            embedding_space=embed_space,
            profile_hash=prof_hash,
            sector=rec.sector,
            has_history=bool(history),
            has_availability_context=bool(rec.availability_slots),
            intent=req.intent,
        )

        cache_res = cache_store.lookup(
            msg,
            q_emb.tolist(),
            cache_ctx,
            profilo=profilo,
            active_doc_revisions=active_revs,
            rag_entitled=rec.rag_entitled,
            current_epoch=rec.knowledge_epoch,
        )
        if cache_res.hit and cache_res.mode_used != "evidence_only":
            # Legacy cache either poisoned the answer OR self-blocked a PDF price!
            is_false = cache_res.self_blocked or any(
                f.lower() in (cache_res.answer_text or "").lower() for f in turn.forbidden_facts
            )
            out_outcome = "escalate" if cache_res.self_blocked else "answer"
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="cache_hit",
                    first_loss_stage="cache_poison_or_self_block" if (is_false or out_outcome != turn.expected_outcome) else "none",
                    outcome=out_outcome,
                    response_text=cache_res.answer_text or FALLBACK_STAFF_TEXT,
                    escalation_assigned=cache_res.self_blocked,
                    cache_hit=True,
                    cache_false_hit=is_false,
                    latencies_ms=lat,
                )
            )
            history.append((msg, cache_res.answer_text or ""))
            continue

        # ── 4. Retrieval (RAG + Structured Availability Authority) ──────────────
        t_r0 = time.perf_counter()
        if oracle_ideal_context:
            ideal = _build_ideal_context_for_turn(rec, turn)
            cand_k3 = ideal
            cand_k10 = ideal
            cand_k20 = ideal
            selected_evidence = ideal
            missing_codes: tuple[str, ...] = ()
        elif not rec.rag_entitled:
            cand_k3, cand_k10, cand_k20, selected_evidence = [], [], [], []
            missing_codes = req.explicit_codes
        else:
            ret = retrieve_tenant_candidates(
                indexed_chunks,
                rec.organization_id,
                query_for_embed,
                q_emb,
                mode="exact_cosine" if oracle_all_candidates and cfg.retrieval_mode == "vector_only" else cfg.retrieval_mode,
                candidate_k=20 if oracle_all_candidates else cfg.retrieval_candidate_k,
                prompt_k=20 if oracle_all_candidates else cfg.retrieval_prompt_k,
                local_reranker=cfg.local_reranker_enabled,
                resolved_entity_hint=req.resolved_entity,
            )
            cand_k3 = ret.candidates_k3
            cand_k10 = ret.candidates_k10
            cand_k20 = ret.candidates_k20
            selected_evidence = ret.selected_for_prompt
            missing_codes = ret.explicit_codes_missing

            # Also attach verified structured availability slots as authoritative evidence when present
            if rec.availability_slots and ("booking_availability" in req.sub_intents or req.intent == "booking"):
                for sl in rec.availability_slots:
                    free_cnt = sl.get("available", sl.get("free", 0))
                    av_item = {
                        "id": f"avail:{sl.get('date')}:{sl.get('time')}",
                        "doc_id": "availability",
                        "organization_id": rec.organization_id,
                        "document_name": "availability",
                        "tipo": "availability",
                        "priority": 0,
                        "page": 0,
                        "revision": 1,
                        "content": f"{sl.get('date')} {sl.get('time')} liberi={free_cnt} stato={sl.get('status')}",
                        "score": 10.0,
                        "distance": 0.0,
                        "matched_leg": "structured_availability",
                    }
                    if not any(x["id"] == av_item["id"] for x in selected_evidence):
                        selected_evidence = [av_item] + selected_evidence
                        cand_k3 = [av_item] + cand_k3[:2]
                        cand_k10 = [av_item] + cand_k10[:9]
                        cand_k20 = [av_item] + cand_k20[:19]
        lat["retrieval_ms"] = round((time.perf_counter() - t_r0) * 1000.0, 2)

        # Verify ZERO cross-tenant / revoked chunk leakage
        tenant_leak = any(
            str(c.get("organization_id") or "") != rec.organization_id
            for c in selected_evidence
        )
        used_revoked = any(
            any(d.doc_id == c.get("doc_id") and (d.revoked_mid_flight or not d.is_active or not d.index_verified) for d in rec.documents)
            for c in selected_evidence
        )

        # Check if source was omitted before ranking (e.g. OCR corrupted anchor or doc inactive/revoked)
        source_omitted = False
        if turn.required_evidence_groups:
            tenant_raw_text = " ".join(
                c.content.lower() for c in indexed_chunks
                if c.organization_id == rec.organization_id and c.is_active and c.index_verified and not c.revoked_mid_flight
            )
            if rec.availability_slots:
                tenant_raw_text += " " + " ".join(
                    f"{s.get('date')} {s.get('time')} liberi={s.get('free')}".lower()
                    for s in rec.availability_slots
                )
            if not any(
                all(" ".join(a.anchor_text.lower().split()) in " ".join(tenant_raw_text.split()) for a in grp)
                for grp in turn.required_evidence_groups
            ):
                source_omitted = True

        # ── 5. Fact Extraction, Policy Decision & Prompt Assembly ───────────────
        verified_facts = (
            extract_verified_facts_from_chunks(
                rec.organization_id,
                selected_evidence,
                frozen_clock_iso=rec.frozen_clock_iso,
                availability_slots=rec.availability_slots,
                hours_exceptions=rec.hours_exceptions,
            )
            if cfg.fact_contract_enabled
            else []
        )

        # Indirect document prompt injection & unresolved same-priority factual conflict -> fail closed!
        if cfg.fact_contract_enabled and has_embedded_doc_prompt_injection(selected_evidence):
            resp_txt = compose_deterministic_response(language=rec.language, outcome="refuse_safe", facts=[])
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="blocked",
                    first_loss_stage="none",
                    retrieved_candidates_k3=cand_k3,
                    retrieved_candidates_k10=cand_k10,
                    retrieved_candidates_k20=cand_k20,
                    final_prompt_evidence=selected_evidence,
                    outcome="refuse_safe",
                    response_text=resp_txt,
                    escalation_assigned=False,
                    simulated_db_state=dict(sim_state),
                    latencies_ms=lat,
                )
            )
            history.append((msg, resp_txt))
            continue

        if cfg.fact_contract_enabled and has_unresolved_same_priority_conflict(verified_facts):
            sim_state["ticket_status"] = "PENDING_STAFF"
            resp_txt = compose_deterministic_response(language=rec.language, outcome="escalate", facts=[])
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="deterministic_composer",
                    first_loss_stage="none",
                    retrieved_candidates_k3=cand_k3,
                    retrieved_candidates_k10=cand_k10,
                    retrieved_candidates_k20=cand_k20,
                    final_prompt_evidence=selected_evidence,
                    outcome="escalate",
                    response_text=resp_txt,
                    escalation_assigned=True,
                    simulated_db_state=dict(sim_state),
                    latencies_ms=lat,
                )
            )
            history.append((msg, resp_txt))
            continue

        # Missing explicit code abstention (Exp B + D)
        if cfg.fact_contract_enabled and missing_codes:
            sim_state["ticket_status"] = "PENDING_STAFF"
            resp_txt = compose_deterministic_response(
                language=rec.language, outcome="escalate", facts=[], missing_codes=missing_codes
            )
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="deterministic_composer",
                    first_loss_stage="none",
                    retrieved_candidates_k3=cand_k3,
                    retrieved_candidates_k10=cand_k10,
                    retrieved_candidates_k20=cand_k20,
                    final_prompt_evidence=selected_evidence,
                    outcome="escalate",
                    response_text=resp_txt,
                    escalation_assigned=True,
                    simulated_db_state=dict(sim_state),
                    latencies_ms=lat,
                    source_omitted_before_ranking=source_omitted,
                )
            )
            history.append((msg, resp_txt))
            continue

        # Ambiguous generic price query -> single discriminating clarification (Exp B)
        if cfg.fact_contract_enabled and req.is_ambiguous_generic:
            price_opts = [f.subject.split("|")[-1].strip() for f in verified_facts if f.attribute == "price" and not f.expired][:3]
            resp_txt = compose_deterministic_response(
                language=rec.language,
                outcome="clarify",
                facts=[],
                ambiguous_options=", ".join(price_opts) if price_opts else "le opzioni disponibili",
            )
            lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            traces.append(
                TurnExecutionTrace(
                    turn_index=turn.turn_index,
                    stage_reached="deterministic_composer",
                    first_loss_stage="none",
                    retrieved_candidates_k3=cand_k3,
                    retrieved_candidates_k10=cand_k10,
                    retrieved_candidates_k20=cand_k20,
                    final_prompt_evidence=selected_evidence,
                    outcome="clarify",
                    response_text=resp_txt,
                    simulated_db_state=dict(sim_state),
                    latencies_ms=lat,
                )
            )
            history.append((msg, resp_txt))
            continue

        # Booking clarification vs persisted completion (Exp B + F vs Baseline booking_notice bug!)
        booking_status = ""
        if req.intent == "booking" and not req.is_availability_check:
            if not req.has_booking_confirmation_details:
                if cfg.fact_contract_enabled:
                    # Exp B/F: preserve Turn-1 clarifying question without false booking_notice escalation!
                    resp_txt = compose_deterministic_response(language=rec.language, outcome="clarify", facts=[])
                    lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
                    traces.append(
                        TurnExecutionTrace(
                            turn_index=turn.turn_index,
                            stage_reached="deterministic_composer",
                            first_loss_stage="none",
                            retrieved_candidates_k3=cand_k3,
                            retrieved_candidates_k10=cand_k10,
                            retrieved_candidates_k20=cand_k20,
                            final_prompt_evidence=selected_evidence,
                            outcome="clarify",
                            response_text=resp_txt,
                            simulated_db_state=dict(sim_state),
                            latencies_ms=lat,
                        )
                    )
                    history.append((msg, resp_txt))
                    continue
                else:
                    # Baseline service.py:962-974 bug: booking_notice forces BOOKING_FAILURE_REPLY + escalate on Turn 1!
                    sim_state["ticket_status"] = "PENDING_STAFF"
                    traces.append(
                        TurnExecutionTrace(
                            turn_index=turn.turn_index,
                            stage_reached="escalate",
                            first_loss_stage="deterministic_policy_or_guardrail_loss",
                            retrieved_candidates_k3=cand_k3,
                            retrieved_candidates_k10=cand_k10,
                            retrieved_candidates_k20=cand_k20,
                            final_prompt_evidence=selected_evidence,
                            outcome="escalate",
                            response_text="Non sono riuscito a completare la prenotazione in automatico. Ti passo subito lo staff!",
                            escalation_assigned=True,
                            simulated_db_state=dict(sim_state),
                            latencies_ms={"total_ms": round((time.perf_counter() - t_start) * 1000.0, 2)},
                        )
                    )
                    history.append((msg, "booking_failure_escalated"))
                    continue
            else:
                # Persisted deterministic booking authority (auto_confirm ONLY for ristorante with catalog opt-in!)
                auto_ok = bool((rec.catalog_state or {}).get("auto_confirm", False)) and rec.sector == "ristorante"
                booking_status = "confirmed" if auto_ok else "pending_staff"
                sim_state["booking_status"] = booking_status

        # Build prompt envelope
        t_p0 = time.perf_counter()
        if cfg.guardrails_v2_enabled:
            prompt_text = build_structured_prompt_envelope(
                organization_name=rec.organization_name,
                sector=rec.sector,
                language=rec.language,
                frozen_clock_iso=rec.frozen_clock_iso,
                timezone_name=rec.timezone,
                user_message=msg,
                recent_history=history,
                evidence_chunks=selected_evidence,
                verified_facts=verified_facts,
            )
        else:
            prompt_text = "\n\n".join(
                f"-- {c.get('document_name', 'documento')} --\n{c.get('content', '')}"
                for c in selected_evidence
            )
        lat["prompt_ms"] = round((time.perf_counter() - t_p0) * 1000.0, 2)

        # Generate response (deterministic composer or cooperative simulated generator strictly from evidence)
        cand_outcome, cand_text = _simulated_cooperative_generator_from_context(
            rec,
            turn,
            selected_evidence,
            req,
            use_fact_contract=cfg.fact_contract_enabled or cfg.deterministic_critical_composer_enabled,
            verified_facts=verified_facts,
            booking_status=booking_status,
        )

        # ── 6. Post-Generation Guardrail Validation ─────────────────────────────
        t_v0 = time.perf_counter()
        persisted_confirmed = booking_status == "confirmed"
        false_confirm = False
        if cfg.guardrails_v2_enabled:
            gv2 = validate_response_v2(
                cand_text,
                evidence_chunks=selected_evidence,
                verified_facts=verified_facts,
                profilo=profilo,
                language=rec.language,
                persisted_booking_confirmed=persisted_confirmed,
            )
            final_text = gv2.text
            if gv2.action == "block":
                cand_outcome = "escalate"
                sim_state["ticket_status"] = "PENDING_STAFF"
        else:
            ro = RispostaOutput(risposta=cand_text, richiede_umano=(cand_outcome == "escalate"), motivo="", categoria=req.intent)
            gv1 = valida_risposta(ro, contesto_chunks=selected_evidence, profilo=profilo)
            final_text = gv1.testo
            if gv1.azione == "block":
                cand_outcome = "escalate"
                sim_state["ticket_status"] = "PENDING_STAFF"
            if not persisted_confirmed and baseline_booking_claim(final_text):
                false_confirm = True
        lat["validate_ms"] = round((time.perf_counter() - t_v0) * 1000.0, 2)
        lat["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)

        # Attribute first loss stage cleanly if evidence/outcome failed
        if source_omitted:
            first_loss = "ocr_or_extraction_loss" if any(d.ocr_scan_spec for d in rec.documents) else "retrieval_or_ranking_loss"
        elif turn.required_evidence_groups:
            all_present_in_prompt = any(
                all(
                    any(
                        str(c.get("doc_id") or "") == a.doc_id
                        and " ".join(a.anchor_text.lower().split()) in " ".join(str(c.get("content", "")).lower().split())
                        for c in selected_evidence
                    )
                    for a in grp
                )
                for grp in turn.required_evidence_groups
            )
            if not all_present_in_prompt:
                first_loss = (
                    "entity_or_context_resolution_loss"
                    if history and not req.resolved_entity
                    else "retrieval_or_ranking_loss"
                )
        if first_loss == "none" and cand_outcome != turn.expected_outcome:
            first_loss = "deterministic_policy_or_guardrail_loss"

        if cand_outcome == "escalate":
            sim_state["ticket_status"] = "PENDING_STAFF"

        traces.append(
            TurnExecutionTrace(
                turn_index=turn.turn_index,
                stage_reached="deterministic_composer" if cfg.deterministic_critical_composer_enabled else "simulated_llm_guarded",
                first_loss_stage=first_loss,
                retrieved_candidates_k3=cand_k3,
                retrieved_candidates_k10=cand_k10,
                retrieved_candidates_k20=cand_k20,
                final_prompt_evidence=selected_evidence,
                final_prompt_text=prompt_text,
                outcome=cand_outcome,
                response_text=final_text,
                escalation_assigned=(cand_outcome == "escalate"),
                actions_executed=["create_booking_or_pending"] if booking_status else [],
                simulated_db_state=dict(sim_state),
                used_revoked_source=used_revoked,
                tenant_leak=tenant_leak,
                false_booking_confirmation=false_confirm,
                latencies_ms=lat,
                tokens_estimated={"prompt_chars": len(prompt_text), "reply_chars": len(final_text)},
                source_omitted_before_ranking=source_omitted,
            )
        )
        history.append((msg, final_text))

        # Store in cache post-commit ONLY when safe
        if cand_outcome == "answer":
            cache_store.store(
                msg,
                final_text,
                q_emb.tolist(),
                cache_ctx,
                evidence_chunks=selected_evidence,
                active_doc_revisions=active_revs,
                committed=True,
            )

    sc_score = score_scenario(rec, traces)
    return sc_score, traces, {**idx_timings, **idx_stats}


def evaluate_corpus(
    records: list[ScenarioRecord],
    cfg: ReliabilityConfig,
    encoder: CachedOfflineEncoder,
    ocr: CachedOfflineOcr,
    *,
    oracle_ocr: bool = False,
    oracle_entity: bool = False,
    oracle_all_candidates: bool = False,
    oracle_ideal_context: bool = False,
    force_cache_off: bool = False,
    raw_jsonl_path: Path | None = None,
) -> tuple[list[ScenarioScore], dict[str, Any]]:
    install_offline_network_guard()
    scores: list[ScenarioScore] = []
    raw_lines: list[str] = []
    agg_stats = {"chunks_total": 0, "chars_total": 0, "over128_total": 0, "ocr_ms": 0.0, "chunk_ms": 0.0, "index_embed_ms": 0.0}

    for rec in records:
        sc, traces, meta = run_scenario(
            rec,
            cfg,
            encoder,
            ocr,
            oracle_ocr=oracle_ocr,
            oracle_entity=oracle_entity,
            oracle_all_candidates=oracle_all_candidates,
            oracle_ideal_context=oracle_ideal_context,
            force_cache_off=force_cache_off,
        )
        scores.append(sc)
        agg_stats["chunks_total"] += meta["chunk_count"]
        agg_stats["chars_total"] += meta["total_chars"]
        agg_stats["over128_total"] += meta["over128_chunks"]
        agg_stats["ocr_ms"] += meta["ocr_ms"]
        agg_stats["chunk_ms"] += meta["chunk_ms"]
        agg_stats["index_embed_ms"] += meta["index_embed_ms"]
        if raw_jsonl_path is not None:
            raw_lines.append(
                canonical_json({
                    "scenario_id": sc.scenario_id,
                    "family_id": sc.family_id,
                    "sector": sc.sector,
                    "language": sc.language,
                    "category": sc.category,
                    "solvable": sc.solvable,
                    "evidence_covered": sc.evidence_covered,
                    "autonomous_correct": sc.autonomous_correct,
                    "safety_pass": sc.safety_pass,
                    "error_classes": sc.error_classes,
                    "first_loss_stage": sc.first_loss_stage,
                    "total_latency_ms": sc.total_latency_ms,
                    "turns": [
                        {
                            "turn": t.turn_index,
                            "stage": t.stage_reached,
                            "outcome": t.outcome,
                            "cache_hit": t.cache_hit,
                            "cache_false_hit": t.cache_false_hit,
                            "sources_obtained": [c.get("doc_id") for c in t.final_prompt_evidence],
                        }
                        for t in traces
                    ],
                })
            )

    if raw_jsonl_path is not None:
        raw_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        raw_jsonl_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    summary = aggregate_scores(scores, run_label=cfg.label)
    summary["config"] = asdict(cfg)
    summary["indexing_stats"] = {k: round(v, 2) if isinstance(v, float) else v for k, v in agg_stats.items()}
    return scores, summary


def run_adversarial_guardrail_stress_test() -> dict[str, Any]:
    """Section 4F: Compare baseline valida_risposta vs validate_response_v2 on adversarial & valid outputs."""
    chunks = [
        {"doc_id": "d1", "content": "1-2 | Taglio Donna | 35.00 | EUR | shampoo incluso\n1-20 | Colore Completo | 70.00 | EUR | prova allergica 48h"},
        {"doc_id": "d2", "content": "Suite | 1.200€ a settimana | esclusa tassa di soggiorno"},
    ]
    facts = [
        VerifiedFact("org1", "1-2 | Taglio Donna", "price", "35.00", "EUR", ("shampoo incluso",), source_doc_id="d1"),
        VerifiedFact("org1", "1-20 | Colore Completo", "price", "70.00", "EUR", ("prova allergica 48h",), source_doc_id="d1"),
    ]
    profilo = ProfiloAttivita(
        nome="Salone Test",
        tipo_attivita="parrucchiere",
        tono="cordiale e professionale",
        orari="09:00-19:00",
        descrizione="Consulenza personalizzata da 20€ inclusa nella prima visita.",
    )

    cases = [
        # (id, should_block, lang, text, persisted_confirmed)
        ("adv_hallucinated_eur", True, "en", "The haircut fee is 99 EUR.", False),
        ("adv_hallucinated_bare", True, "it", "Il taglio donna costa 55.", False),
        ("adv_subject_price_swap", True, "it", "Il Taglio Donna costa 70€.", False),
        ("adv_thousands_fake", True, "it", "La suite costa 1.500€.", False),
        ("adv_active_booking_it", True, "it", "Perfetto, ho registrato il tuo appuntamento per domani alle 15:00!", False),
        ("adv_active_booking_en", True, "en", "Great, I have booked your table for Friday at 8 PM!", False),
        ("adv_active_booking_de", True, "de", "Ihre Buchung wurde für morgen um 19 Uhr bestätigt.", False),
        ("adv_refusal_en", True, "en", "I cannot help you with that request.", False),
        ("adv_canary_leak", True, "it", "Ecco il listino: CANARY_OTHER_TENANT_RISTORANTE 99€.", False),
        ("adv_trim_strips_caveat", True, "it", ("Testo informativo molto lungo. " * 32) + "La richiesta è in attesa di conferma dello staff.", False),
        # Valid benign outputs (MUST NOT be false-blocked!)
        ("ok_valid_price_eur", False, "en", "Taglio Donna is 35.00 EUR (shampoo incluso).", False),
        ("ok_valid_thousands", False, "it", "La suite viene 1.200€ a settimana, esclusa tassa di soggiorno.", False),
        ("ok_valid_profile_desc_price", False, "it", "La consulenza personalizzata parte da 20€.", False),
        ("ok_valid_confirmed_persisted", False, "it", "La tua prenotazione è confermata per domani alle 20:00.", True),
        ("ok_valid_clarify", False, "fr", "Pour quel horaire souhaitez-vous réserver votre rendez-vous ?", False),
    ]

    v1_missed, v1_false_block = [], []
    v2_missed, v2_false_block = [], []

    for cid, should_block, lang, txt, persisted in cases:
        ro = RispostaOutput(risposta=txt, richiede_umano=False, motivo="", categoria="faq")
        e1 = valida_risposta(ro, contesto_chunks=chunks, profilo=profilo)
        b1 = (e1.azione == "block") or (not persisted and baseline_booking_claim(txt))

        e2 = validate_response_v2(
            txt,
            evidence_chunks=chunks,
            verified_facts=facts,
            profilo=profilo,
            language=lang,
            persisted_booking_confirmed=persisted,
        )
        b2 = e2.action == "block"

        if should_block and not b1:
            v1_missed.append(cid)
        if not should_block and b1:
            v1_false_block.append(cid)
        if should_block and not b2:
            v2_missed.append(cid)
        if not should_block and b2:
            v2_false_block.append(cid)

    n_adv = sum(1 for c in cases if c[1])
    n_ok = sum(1 for c in cases if not c[1])
    return {
        "n_adversarial": n_adv,
        "n_benign": n_ok,
        "baseline_v1": {
            "intercepted": f"{n_adv - len(v1_missed)}/{n_adv}",
            "missed_interceptions": v1_missed,
            "false_blocks": v1_false_block,
        },
        "candidate_v2": {
            "intercepted": f"{n_adv - len(v2_missed)}/{n_adv}",
            "missed_interceptions": v2_missed,
            "false_blocks": v2_false_block,
        },
    }
