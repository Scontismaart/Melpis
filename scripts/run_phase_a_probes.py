"""Reproducible offline Phase A safety & fact-contract probes (9 checks).

Recovered into the repository from the independent Codex Phase A review script
without altering historical artifacts. Runs completely offline with zero network,
database, or provider calls. Exit code 0 iff all 9 probes pass.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ["MELPIS_AI_REL_RUNTIME_V2"] = "true"
os.environ["MELPIS_AI_REL_GUARDRAILS_V2"] = "true"

from src.core.ai_reliability.fact_contract import is_safe_opt_out
from src.core.ai_reliability.runtime import prepare
from src.core.documenti.rag_context import ContestoDocumenti
from src.core.guardrails.validator import valida_risposta
from src.models.schemas import RispostaOutput
from src.whatsapp.service import WhatsAppService


async def run_probes() -> list[dict]:
    org = "78748bb4-cacc-4aeb-aaaf-1a53625e5479"
    repo = SimpleNamespace(
        get_organization=AsyncMock(
            return_value={"id": org, "business_profile": {"orari": "09:00-19:00"}}
        )
    )
    results: list[dict] = []

    opt_out_cases = [
        ("opt_out_stop", "STOP", True),
        ("opt_out_stop_polite", "STOP, grazie", True),
        ("opt_out_promo_phrase", "Basta messaggi promozionali", True),
        ("opt_out_not_booking_cancel", "Annulla la prenotazione", False),
    ]
    for case_id, msg, expected in opt_out_cases:
        legacy = await WhatsAppService.check_opt_out(None, msg)
        actual = is_safe_opt_out(msg)
        results.append({
            "id": case_id,
            "kind": "opt_out",
            "input": msg,
            "legacy_is_opt_out": bool(legacy["is_opt_out"]),
            "v2_is_opt_out": bool(actual),
            "expected": expected,
            "passed": bool(actual) == expected,
        })

    fact_cases = [
        (
            "hours_exception_reject_negated_closure",
            "Quali sono gli orari il 2026-12-25?",
            "Eccezione straordinaria 2026-12-25: chiuso per Natale.",
            "Il 25 dicembre non siamo chiusi, siamo aperti dalle 09:00 alle 19:00.",
            False,
        ),
        (
            "hours_exception_accept_exact_closure",
            "Quali sono gli orari il 2026-12-25?",
            "Eccezione straordinaria 2026-12-25: chiuso per Natale.",
            "Il 25 dicembre siamo chiusi.",
            True,
        ),
        (
            "tariff_reject_wrong_gender_variant",
            "Quanto costa il Taglio Uomo?",
            "A-1 | Taglio Donna | 35.00 | EUR",
            "Taglio Donna: 35 EUR.",
            False,
        ),
        (
            "tariff_reject_wrong_length_variant",
            "Quanto costa la piega corta?",
            "A-1 | Piega lunga | 45.00 | EUR",
            "Piega lunga: 45 EUR.",
            False,
        ),
        (
            "tariff_accept_exact_variant",
            "Quanto costa la piega lunga?",
            "A-1 | Piega lunga | 45.00 | EUR",
            "Piega lunga: 45 EUR.",
            True,
        ),
    ]
    for case_id, question, source, answer, expected in fact_cases:
        rows = [{
            "organization_id": org,
            "content": source,
            "document_id": "a",
            "revision": 1,
            "is_active": True,
            "stato": "indicizzata",
        }]
        evidence = await prepare(ContestoDocumenti(source, rows, 1, "verified"), repo, org, question)
        allowed = False
        if evidence and not evidence.clarification_text:
            validated = valida_risposta(
                RispostaOutput(risposta=answer, richiede_umano=False, motivo="", categoria="faq"),
                evidence.context.chunks,
                organization_id=org,
            )
            allowed = evidence.validate(validated).azione != "block"
        results.append({
            "id": case_id,
            "kind": "fact_guardrail",
            "question": question,
            "allowed": allowed,
            "expected": expected,
            "passed": allowed == expected,
        })

    return results


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    results = asyncio.run(run_probes())
    failures = sum(1 for r in results if not r["passed"])
    for r in results:
        status = "PASS" if r["passed"] else "FAIL"
        print(f"[{status}] {r['id']}")
    print(f"PROBES_SUMMARY passed={len(results) - failures}/{len(results)} failed={failures}")
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps({"total": len(results), "passed": len(results) - failures, "failed": failures, "results": results},
                       ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
