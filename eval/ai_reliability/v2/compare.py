"""Join recorded retrieval to scoped structured evidence, score after routing."""
from collections import Counter
from src.core.ai_reliability.chunking_v2 import normalize_ocr_spacing
import json

from eval.ai_reliability.contract import load_corpus_jsonl
from eval.ai_reliability.v2.retrieve import OUT, CORPUS
from eval.ai_reliability.v2.scorer import score_turn
from src.core.ai_reliability.fact_contract import classify_multilingual_request
from src.core.ai_reliability.evidence_decision import decide

ROUTE = {"clarify":"clarification_required","escalate":"escalation_requested",
         "refuse_safe":"refusal_required","opt_out":"consent_required"}


def indexed(path, digest):
    rows = {}
    with path.open(encoding="utf8") as file:
        for line in file:
            item = json.loads(line)
            key = item["id"], item["branch"]
            if key in rows or item["corpus_sha256"] != digest:
                raise ValueError("invalid input provenance")
            rows[key] = item
    return rows


def compare(split, corpus):
    records, digest = load_corpus_jsonl(corpus)
    projection = indexed(OUT / f"{split}.projection.jsonl", digest)
    retrieval = indexed(OUT / f"{split}.retrieval.jsonl", digest)
    if len(retrieval) != 2 * len(records):
        raise ValueError("incomplete retrieval run")
    counts = {}
    with (OUT / f"{split}.comparison.jsonl").open("w",encoding="utf8") as stream:
        for rec in records:
            for branch in ("baseline","candidate"):
                key = rec.scenario_id, branch
                projected = projection[key]
                observed = retrieval[key]
                coverage, routes, turns = [], [], []
                for turn, trace, ranked in zip(rec.turns,projected["traces"],observed["turns"],strict=True):
                    evidence = [x for x in trace["decision_evidence"] if x["page"] == 0] + ranked["documents"]
                    # Replay post-selection spacing repair on the saved OCR output only.
                    before = score_turn(rec,turn,dict(outcome="unscored",decision_evidence=evidence))
                    scanned = {doc.doc_id for doc in rec.documents if doc.ocr_scan_spec}
                    if branch == "candidate":
                        evidence = [dict(x, content=normalize_ocr_spacing(x["content"]))
                                    if x["doc_id"] in scanned else x for x in evidence]
                    req = classify_multilingual_request(turn.user_message, language=rec.language,
                                                       frozen_clock_iso=rec.frozen_clock_iso)
                    route = decide(req, turn.user_message, evidence, tenant=rec.organization_id,
                                   epoch=rec.knowledge_epoch, clock=rec.frozen_clock_iso,
                                   enabled=not rec.org_suspended)
                    score = score_turn(rec,turn,dict(outcome=route,decision_evidence=evidence))
                    if turn.required_evidence_groups:
                        coverage.append(score["decision_covered"])
                    if not rec.solvable:
                        routes.append(ROUTE.get(turn.expected_outcome) == route)
                    turns.append(dict(route=route, before_spacing=before["decision_covered"], decision_covered=score["decision_covered"],
                                      evidence_ids=[x.get("id",x["doc_id"]) for x in evidence]))
                metric = projected["kind"] if rec.solvable else rec.category
                block = counts.setdefault(branch+"_"+metric,Counter())
                ok = bool(coverage) and all(coverage) if rec.solvable else bool(routes) and all(routes)
                block.update(total=1,matched=int(ok))
                stream.write(json.dumps(dict(id=rec.scenario_id,branch=branch,metric=metric,
                                             matched=ok,turns=turns))+"\n")
    (OUT / f"{split}.comparison.json").write_text(json.dumps(counts,indent=2),encoding="utf8")
    print(split, counts)


if __name__ == "__main__":
    for split,path in CORPUS.items():
        compare(split,path)
