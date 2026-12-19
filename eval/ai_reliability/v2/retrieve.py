"""Diagnostic retrieval for synthetic corpora only. No generator or oracle."""
from dataclasses import dataclass
from datetime import date
import json
import os
from pathlib import Path
from time import perf_counter
from uuid import UUID

from eval.ai_reliability.contract import SyntheticDocument, load_corpus_jsonl

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "v2" / "results"
CORPUS = {"dev": ROOT / "dev/dev_250.jsonl", "diagnostic": ROOT / "holdout_sealed/reserved_500.jsonl"}


@dataclass(frozen=True)
class Documents:
    organization_id: str
    documents: tuple[SyntheticDocument, ...]
    other_tenant_decoys: tuple[SyntheticDocument, ...] = ()


def current(doc, org, day):
    return (doc.organization_id == org and doc.is_active and doc.index_verified
            and not doc.revoked_mid_flight and doc.revision > 0
            and (not doc.valid_from or date.fromisoformat(doc.valid_from) <= day)
            and (not doc.valid_until or day <= date.fromisoformat(doc.valid_until)))


def retrieve(pool, messages, cfg, encoder, ocr):
    from eval.ai_reliability.harness import _index_scenario_documents
    from src.core.ai_reliability.hybrid_retrieval import retrieve_tenant_candidates
    start = perf_counter()
    chunks, _, _, _ = _index_scenario_documents(pool, cfg, encoder, ocr)
    index_ms = (perf_counter() - start) * 1000
    revisions = {d.doc_id: d.revision for d in pool.documents}
    for query in messages:
        start = perf_counter()
        selected = []
        if chunks:
            vector = encoder.encode_batch([query], "query")[0]
            result = retrieve_tenant_candidates(
                chunks, pool.organization_id, query, vector, mode=cfg.retrieval_mode,
                candidate_k=cfg.retrieval_candidate_k, prompt_k=cfg.retrieval_prompt_k)
            for row in result.candidates_k20 + result.selected_for_prompt:
                if row["organization_id"] != pool.organization_id or revisions.get(row["doc_id"]) != row["revision"]:
                    raise PermissionError("retrieval scope")
            selected = [dict(row, source_kind=row["tipo"], field_name="") for row in result.selected_for_prompt]
        yield dict(documents=selected, index_ms=index_ms, retrieval_ms=(perf_counter()-start)*1000)


def main():
    for key in list(os.environ):
        if key.startswith("MELPIS_AI_REL_"):
            del os.environ[key]
    from eval.ai_reliability.harness import (
        CachedOfflineEncoder, CachedOfflineOcr, ReliabilityConfig, install_offline_network_guard)
    install_offline_network_guard()

    class StrictOcr(CachedOfflineOcr):
        def extract_scanned_page(self, *args, **kwargs):
            result, elapsed = super().extract_scanned_page(*args, **kwargs)
            return result or " ", elapsed  # never fall back to source text

    encoder, ocr = CachedOfflineEncoder(), StrictOcr()
    OUT.mkdir(exist_ok=True)
    configs = {"baseline": ReliabilityConfig(), "candidate": ReliabilityConfig(
        adaptive_chunking_enabled=True, retrieval_mode="hybrid_rrf",
        retrieval_candidate_k=10, retrieval_prompt_k=4, ocr_layout_grouping_enabled=True)}
    for split, path in CORPUS.items():
        records, digest = load_corpus_jsonl(path)
        with (OUT / f"{split}.retrieval.jsonl").open("w", encoding="utf8") as stream:
            for rec in records:
                org = rec.organization_id
                if str(UUID(org)) != org:
                    raise PermissionError("invalid scope")
                day = date.fromisoformat(rec.frozen_clock_iso[:10])
                docs = tuple(d for d in rec.documents if current(d, org, day)) if rec.rag_entitled and not rec.org_suspended else ()
                pool = Documents(org, docs, rec.other_tenant_decoys if docs else ())
                for label, cfg in configs.items():
                    turns = list(retrieve(pool, [t.user_message for t in rec.turns], cfg, encoder, ocr))
                    stream.write(json.dumps(dict(id=rec.scenario_id, corpus_sha256=digest, branch=label, turns=turns))+"\n")
                stream.flush()


if __name__ == "__main__":
    main()
