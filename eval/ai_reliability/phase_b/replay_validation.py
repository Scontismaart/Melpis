"""Offline diagnostic only. Replay recorded V2 text, never a provider or a sealed sample."""
import asyncio
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.core.ai_reliability import runtime
from src.core.guardrails.validator import valida_risposta
from src.models.schemas import RispostaOutput


async def replay(path: Path, clock: datetime):
    if path.name != "iten22-results.jsonl" or clock.tzinfo is None:
        raise ValueError("Expected historical IT/EN event log and timezone-aware business clock")
    turns = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("run") != "iten22":
            raise ValueError("Unexpected run")
        key = (row["model"], row["index"], row["turn"])
        previous = turns.get(key, {})
        for field in ("before_validation", "input_text", "evidence", "final_validation"):
            if field in previous and previous[field] != row.get(field):
                raise ValueError("Inconsistent events for one turn")
        turns[key] = row
    counts = Counter()
    # The historical transcript stores evidence strings, not full source metadata,
    # structured actions or tenant profiles. Reconstruct only the text checks.
    org = "73000000-0000-4000-8000-000000000001"
    repo = SimpleNamespace(get_organization=AsyncMock(return_value={
        "id": org, "business_profile": {}, "timezone": "Europe/Rome",
    }))
    with patch.dict("os.environ", {"MELPIS_AI_REL_GUARDRAILS_V2": "1"}), patch.object(
            runtime, "utc_now", return_value=clock):
        for (model, _, _), row in turns.items():
            if not row.get("before_validation") or not row.get("scope_ok"):
                counts[model, "no_replay", "unknown"] += 1
                continue
            ctx = SimpleNamespace(knowledge_epoch=1, chunks=[
                dict(organization_id=org, document_id="fixture", revision=1, is_active=True,
                     stato="indicizzata", tipo="upload", content=line) for line in row["evidence"]
            ])
            ev = await runtime.prepare(ctx, repo, org, row["input_text"])
            result = "no_generation"
            if ev and not ev.clarification_text:
                reply = RispostaOutput(risposta=row["before_validation"], richiede_umano=False, motivo="")
                verdict = ev.validate(valida_risposta(reply, ev.context.chunks, organization_id=org))
                result = verdict.motivo or verdict.azione
            counts[model, row["final_validation"][1] or row["final_validation"][0], result] += 1
    return counts


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--clock", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    for labels, count in sorted(asyncio.run(replay(args.log, args.clock)).items()):
        print(*labels, count)
