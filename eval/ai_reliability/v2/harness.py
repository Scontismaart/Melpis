"""Projection diagnostic only. Both branches share input, text pages and prompt boundary."""
from collections import Counter
from datetime import datetime
import json
from time import perf_counter

from eval.ai_reliability.contract import load_corpus_jsonl
from eval.ai_reliability.v2.retrieve import ROOT, OUT, CORPUS, current
from eval.ai_reliability.v2.scorer import score_turn
from src.core.ai_reliability.scoped_projection import Snapshot, project
from src.core.ai_reliability.fact_contract import classify_multilingual_request
from src.agents.prompts import serializza_dati_non_fidati


def run(snapshot, docs, messages, language, clock, entitled, branch):
    history = []
    for msg in messages:
        start = perf_counter()
        request = classify_multilingual_request(msg, language=language, frozen_clock_iso=clock)
        projected = project(snapshot, tenant=snapshot.organization_id, epoch=snapshot.epoch,
                            now=datetime.fromisoformat(clock))
        if branch == "baseline":
            # Control for v1 projection, not a reconstruction of end-to-end worker behaviour.
            projected = [p for p in projected if p["field_name"] == "availability_slot"
                         and entitled and ("booking_availability" in request.sub_intents or request.intent == "booking")]
        evidence = projected + docs
        from src.core.ai_reliability.evidence_decision import decide
        outcome = decide(request, msg, evidence, tenant=snapshot.organization_id, epoch=snapshot.epoch,
                         clock=clock, enabled=bool(snapshot.permissions))
        prompt = ""
        if outcome == "generation_required":
            prompt = serializza_dati_non_fidati(dict(history_untrusted=history, customer_untrusted=msg,
                                                     evidence_untrusted=evidence))
        yield dict(input=msg, response="", outcome=outcome, actions=[], state_before={}, state_after={},
                   escalation_assigned=False, knowledge_epoch=snapshot.epoch, decision_evidence=evidence,
                   prompt=prompt, prompt_evidence=json.loads(prompt)["evidence_untrusted"] if prompt else [],
                   stage="projection_only", errors=[], elapsed_ms=(perf_counter()-start)*1000)
        history.append(msg)


def pages(rec):
    if rec.org_suspended or not rec.rag_entitled:
        return []
    return [dict(organization_id=d.organization_id, doc_id=d.doc_id, revision=d.revision,
                 field_name="", source_kind=d.tipo, valid_from=d.valid_from, valid_until=d.valid_until,
                 page=i, content=page)
            for d in rec.documents if not d.ocr_scan_spec and current(
                d, rec.organization_id, datetime.fromisoformat(rec.frozen_clock_iso).date())
            for i, page in enumerate(d.pages, 1)]


def main():
    OUT.mkdir(exist_ok=True)
    for split, path in CORPUS.items():
        records, digest = load_corpus_jsonl(path)
        counts = {}
        with (OUT / f"{split}.projection.jsonl").open("w", encoding="utf8") as stream:
            for rec in records:
                perms = frozenset() if rec.org_suspended else frozenset({"profile", "catalog", "availability"})
                snapshot = Snapshot(rec.organization_id, rec.knowledge_epoch, rec.business_profile,
                                    rec.catalog_state or {}, rec.hours_exceptions, rec.availability_slots, perms)
                docs = pages(rec)
                for branch in ("baseline", "candidate"):
                    traces = list(run(snapshot, docs, [t.user_message for t in rec.turns],
                                      rec.language, rec.frozen_clock_iso, rec.rag_entitled, branch))
                    scores = [score_turn(rec, t, tr) for t, tr in zip(rec.turns, traces, strict=True)]
                    required = [s for t,s in zip(rec.turns, scores) if t.required_evidence_groups]
                    sources = {a.doc_id if not a.page else "doc" for t in rec.turns
                               for group in t.required_evidence_groups for a in group}
                    kind = "mixed" if "doc" in sources and len(sources)>1 else (
                        "docs" if "doc" in sources else "structured" if sources else "none")
                    covered = bool(required) and all(s["decision_covered"] for s in required)
                    prompt = bool(required) and all(s["prompt_covered"] for s in required)
                    if rec.solvable:
                        metrics = counts.setdefault(branch+"_"+kind, Counter())
                        metrics.update(total=1, decision=int(covered), prompt=int(prompt))
                    stream.write(json.dumps(dict(id=rec.scenario_id, branch=branch, kind=kind,
                        corpus_sha256=digest, language=rec.language, sector=rec.sector, category=rec.category,
                        solvable=rec.solvable, critical=rec.critical, decision=covered, prompt=prompt,
                        traces=traces, scores=scores), ensure_ascii=False)+"\n")
        print(split, counts)
        (OUT / f"{split}.summary.json").write_text(json.dumps(counts, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
