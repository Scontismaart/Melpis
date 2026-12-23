from datetime import datetime

import pytest

from src.core.ai_reliability.fact_contract import classify_multilingual_request
from src.core.ai_reliability.promotion_scope import current_evidence
from src.core.documenti.chunking import chunk_testo

NOW = datetime.fromisoformat("2028-04-15T22:30:00+00:00")
TARIFF = "CD27 | Cufflinks | 22 EUR"


def select(chunks, question="How much is CD27?", zone="Europe/Rome"):
    rows = [
        {
            "organization_id": "710bc44f-1e62-4926-946c-c44277c73813",
            "content": c,
            "revision": 3,
        }
        for c in chunks
    ]
    request = classify_multilingual_request(
        question, language="en", frozen_clock_iso=NOW.isoformat()
    )
    return current_evidence(rows, request, question, now=NOW, timezone_name=zone)


@pytest.mark.parametrize(
    "heading",
    [
        "Special offers until April 15, 2028",
        "Promozione valida fino al 15 aprile 2028",
        "Offre valable jusqu’au 15 avril 2028",
        "Oferta hasta 15 de abril de 2028",
        "Aktion bis 15. April 2028",
        "Valid until 2028-04-15",
        "Promozione valida fino al 15/04/2028",
    ],
)
def test_local_expiry_inclusive(heading):
    chunks = chunk_testo(heading + "\n" + TARIFF)
    assert not select(chunks)
    assert select(chunks, zone="America/Chicago")[0]["content"] == chunks[0]


@pytest.mark.parametrize(
    "heading",
    [
        "Promotion until 2028-04-31",
        "Promotion from 2028-04-21 to 2028-04-30",
        "Offerta scaduta",
        "Promo estiva",
    ],
)
def test_unverifiable_and_future_offers(heading):
    assert not select(chunk_testo(heading + "\n" + TARIFF))


def test_keep_valid_price_not_unrelated_substitute():
    expired = "Promotion until 2026-10-25\n" + TARIFF
    regular = "Regular prices\nCD27 | Cufflinks | 33 EUR"
    pages = chunk_testo(expired + "\n" + regular)
    assert [r["content"] for r in select(pages)] == [regular]
    assert not select(pages, "Is the promotion for CD27 still valid?")
    assert not select([expired, regular.replace("CD27", "CD28")])
    assert len(select([regular])) == 1


@pytest.mark.parametrize("adaptive", ["true", "false"])
def test_repeat_conditions_and_columns_without_leakage(monkeypatch, adaptive):
    monkeypatch.setenv("MELPIS_AI_REL_ADAPTIVE_CHUNKING", adaptive)
    monkeypatch.setattr("src.core.documenti.chunking._local_tokenizer", lambda: None)
    conditions = "Promotion from 2028-04-14 to 2028-04-16\nCode | Name | Price"
    rows = [f"SF{i} | Bowl | 27 EUR" for i in range(10)]
    chunks = chunk_testo(conditions + "\n" + "\n".join(rows), size=99)
    assert len(chunks) > 1
    assert all(c.startswith(conditions) and len(c) <= 99 for c in chunks)
    assert len(select(chunks, "How much is SF4?")) == len(chunks)
    with pytest.raises(ValueError, match="chunk_limit"):
        chunk_testo(conditions + "\n" + "x" * 100, size=99)


@pytest.mark.asyncio
async def test_filter_before_generation_and_validation(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.core.ai_reliability import runtime
    from src.core.guardrails.validator import EsitoValidazione

    monkeypatch.setenv("MELPIS_AI_REL_GUARDRAILS_V2", "1")
    monkeypatch.setattr(runtime, "utc_now", lambda: NOW)
    repo = SimpleNamespace(
        get_organization=AsyncMock(
            return_value={
                "id": "710bc44f-1e62-4926-946c-c44277c73813",
                "business_profile": {"orari": "Mon-Fri 08:00-17:00"},
                "timezone": "Europe/Rome",
            }
        )
    )

    async def lookup(page):
        context = SimpleNamespace(
            knowledge_epoch=4,
            chunks=[
                {
                    "organization_id": "710bc44f-1e62-4926-946c-c44277c73813",
                    "document_id": "doc",
                    "is_active": True,
                    "revision": 2,
                    "stato": "indicizzata",
                    "content": line,
                    "tipo": "upload",
                }
                for line in chunk_testo(page)
            ],
        )
        return await runtime.prepare(
            context, repo, "710bc44f-1e62-4926-946c-c44277c73813", "How much is CD27?"
        )

    from datetime import timedelta
    current = await lookup("Offer valid until 2028-04-16\n" + TARIFF)
    assert current
    monkeypatch.setattr(runtime, "utc_now", lambda: NOW + timedelta(days=1))
    assert current.validate(EsitoValidazione("none", "CD27 costs 22 EUR.")).motivo == "business_day_changed"
    monkeypatch.setattr(runtime, "utc_now", lambda: NOW)
    old = "Offer valid until 2028-04-15\n" + TARIFF
    assert await lookup(old) is None
    evidence = await lookup(old + "\nStandard prices\nCD27 | Cufflinks | 33 EUR")
    assert evidence
    assert all("22 EUR" not in row["content"] for row in evidence.context.chunks)
    assert (
        evidence.validate(EsitoValidazione("none", "CD27 costs 33 EUR.")).azione
        == "none"
    )
    assert (
        evidence.validate(EsitoValidazione("none", "CD27 costs 22 EUR.")).azione
        == "block"
    )


def test_unrelated_expired_offers_do_not_hide_current_promotions_or_opening_hours():
    chunks = chunk_testo(
        "Sale until 2026-01-21\nGD45 | Glass | 6 EUR\n"
        "Promotion until 2028-04-25\n" + TARIFF
    )
    assert select(chunks, "How much is the offer for CD27?")[0]["content"].endswith(
        TARIFF
    )
    assert not select(chunks, "How much is the offer for GD45?")
    opening = "LG | Montag bis Samstag | 10:00-17:00"
    assert select([opening], "Opening hours?")[0]["content"] == opening
