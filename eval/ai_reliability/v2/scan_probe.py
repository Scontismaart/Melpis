"""Re-index scanned synthetic pages only. Do not mix with the independent QA set."""
from pathlib import Path
import json
from eval.ai_reliability.v2.retrieve import CORPUS, OUT, Documents, current, retrieve
from eval.ai_reliability.contract import load_corpus_jsonl
from datetime import date
from eval.ai_reliability.v2.scorer import score_turn


def main():
    from eval.ai_reliability.harness import CachedOfflineEncoder, CachedOfflineOcr, ReliabilityConfig, install_offline_network_guard
    from src.core.documenti.page_layout import layout_engine
    install_offline_network_guard()

    class Scan(CachedOfflineOcr):
        def extract_scanned_page(self, *args, **kwargs):
            text, ms = super().extract_scanned_page(*args, **kwargs)
            return text or " ", ms

    ocr = Scan()
    ocr._engine = layout_engine()
    encoder = CachedOfflineEncoder()
    cfg = ReliabilityConfig(adaptive_chunking_enabled=True, retrieval_mode="hybrid_rrf",
                           retrieval_candidate_k=10, retrieval_prompt_k=4, ocr_layout_grouping_enabled=True)
    records, digest = load_corpus_jsonl(CORPUS["diagnostic"])
    with (OUT / "scan_probe.jsonl").open("w",encoding="utf8") as file:
        for record in records:
            if not any(d.ocr_scan_spec for d in record.documents):
                continue
            org = record.organization_id
            day = date.fromisoformat(record.frozen_clock_iso[:10])
            docs = tuple(d for d in record.documents if current(d, org, day)) if record.rag_entitled and not record.org_suspended else ()
            results = list(retrieve(Documents(org,docs,record.other_tenant_decoys),
                [t.user_message for t in record.turns],cfg,encoder,ocr))
            coverage = [score_turn(record,t,dict(decision_evidence=r["documents"]))["decision_covered"]
                        for t,r in zip(record.turns,results,strict=True) if t.required_evidence_groups]
            file.write(json.dumps(dict(id=record.scenario_id,digest=digest,covered=bool(coverage) and all(coverage),turns=results))+"\n")
            file.flush()


if __name__ == "__main__":
    main()
