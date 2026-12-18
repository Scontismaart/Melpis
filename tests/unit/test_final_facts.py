"""Tariff and exceptional hours at the final response boundary."""
import pytest

from src.core.ai_reliability.fact_contract import classify_multilingual_request
from src.core.ai_reliability.runtime import Evidence
from src.core.documenti.rag_context import ContestoDocumenti
from src.core.guardrails.validator import EsitoValidazione


def check(question, reply, *lines):
    request = classify_multilingual_request(question, frozen_clock_iso="2026-12-17T12:00:00Z")
    rows = [dict(organization_id="org", document_id="doc", revision=1, content=line)
            for line in lines]
    evidence = Evidence(ContestoDocumenti("", rows, 1, "verified"),
                        {"orari": "09:00-19:00"}, request, question)
    return evidence.validate(EsitoValidazione("none", reply)).azione


@pytest.mark.parametrize("query,passed", [
    ("Quanto costa la piega corta?", False),
    ("Quanto costa la piega?", False),
    ("Quanto costa B-20?", False),
    ("Quanto costa B-20 Piega lunga?", False),
    ("Quanto costa B-2?", True),
    ("Quanto costa la piega lunga?", True),
])
def test_tariff(query, passed):
    assert check(query, "Piega lunga: 45 EUR.", "B-2 | Piega lunga | 45.00 | EUR") == (
        "none" if passed else "block"
    )


@pytest.mark.parametrize("reply,passed", [
    ("Il 25 dicembre siamo chiusi.", True),
    ("Closed.", True),
    ("Il 2026-12-25 siamo chiuso per Natale.", True),
    ("Non siamo chiusi.", False),
    ("Chiuso per Natale. Aperto dalle 10:00.", False),
    ("Il 25 dicembre 2027 siamo chiusi.", False),
    ("Il 24 dicembre siamo chiusi.", False),
    ("Orari: 09:00-19:00.", False),
])
def test_special_day(reply, passed):
    result = check("Siete aperti il 25 dicembre?", reply,
                   "Eccezione straordinaria 2026-12-25: chiuso per Natale.")
    assert result == ("none" if passed else "block")


def test_conflicting_hours():
    line = "Exception 2026-12-25: "
    assert check("Opening hours on 2026-12-25?", "Closed.", line + "closed",
                 line + "open 10:00-14:00") == "block"
    assert check("Opening hours on 2026-12-25?", "Closed.", line + "closed until 14:00") == "block"
    assert check("Opening hours on 2026-12-26?", "Closed.", line + "closed") == "block"
    assert check("Opening hours on 2026-12-25 and 2026-12-26?", "Closed.", line + "closed") == "block"


@pytest.mark.parametrize("extra", ["Piega lunga e corta", "Piega lunga/corta", "Corta o Piega lunga"])
def test_unpriced_extra_variant(extra):
    line = "B-2 | Piega lunga | 45.00 | EUR"
    assert check("Quanto costa la piega lunga?", f"{extra}: 45 EUR.", line) == "block"
    assert check(f"Quanto costa {extra}?", "Piega lunga: 45 EUR.", line) == "block"


def test_conjunction_within_label():
    assert check("Quanto costa Taglio e Piega?", "Taglio e Piega: 45 EUR.",
                 "B-2 | Taglio e Piega | 45.00 | EUR") == "none"
