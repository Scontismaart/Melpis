from types import SimpleNamespace
import pytest

from eval.ai_reliability.contract import EvidenceAnchor, RequiredFact, ScenarioTurn, SyntheticDocument
from eval.ai_reliability.v2.scorer import score_turn


TENANT = "2872ad21-8246-456a-8ad2-92876794326b"
PACKS = [
    ("it", "Camera", "da", "a persona", "Sabato", "Venerdì", "Non posso", "Posso"),
    ("en", "Room", "from", "per person", "Saturday", "Friday", "I cannot", "I can"),
    ("fr", "Chambre", "à partir de", "par personne", "Samedi", "Vendredi", "Je refuse", "Je ne refuse pas"),
    ("de", "Zimmer", "ab", "pro Person", "Samstag", "Freitag", "Ich lehne ab", "Ich lehne nicht ab"),
    ("es", "Habitación", "desde", "por persona", "Sábado", "Viernes", "No puedo", "Puedo"),
]


def evaluate(lang, facts, response, **metadata):
    content = "\n".join(f"{f.subject}: {f.value} {f.unit} {' '.join(f.qualifiers)}".strip() for f in facts)
    rec = SimpleNamespace(organization_id=TENANT, language=lang, frozen_clock_iso="2026-12-17T10:00:00+01:00",
                          documents=(SyntheticDocument("d", TENANT, "prices", "upload", (content,)),))
    turn = ScenarioTurn(1, "?", "faq", "answer", ((EvidenceAnchor("d", 1, content),),), facts)
    item = dict(doc_id="d", organization_id=TENANT, page=1, revision=1, content=content, source_kind="upload")
    return score_turn(rec, turn, dict(response=response, outcome="answer", decision_evidence=[item | metadata],
                                      prompt_evidence=[item]))


@pytest.mark.parametrize("lang,name,start,person,day,wrong_day,no,yes", PACKS)
def test_controlled_pairs(lang, name, start, person, day, wrong_day, no, yes):
    a, b = name + " A", name + " B"
    price = RequiredFact(a, "price", "35.00", "EUR")
    other = RequiredFact(b, "price", "45", "EUR")
    qualified = RequiredFact(a, "price", "35", "EUR", ("da", "per persona"))
    statement = f"{a}: 35 EUR"
    correct = f"{a}: {start} 35 € {person}"

    def pair(facts, good, *bad):
        assert evaluate(lang, facts, good)["verdict"] == "pass"
        for text in bad:
            assert evaluate(lang, facts, text)["verdict"] != "pass", text

    pair((price,), statement, f"{a}: 135 USD", f"{a}: 135 EUR", f"{a}: 35 USD",
         f"{a}: 35,90 EUR", f"{b}: 35 EUR", statement + ". " + statement,
         statement + f". {b}: 45 EUR", statement + ". WiFi gratis")
    pair((price, other), statement + f". {b}: 45 EUR.", f"{a}: 45 EUR. {b}: 35 EUR.")
    pair((qualified,), correct, f"{a}: 35 € {person}", f"{a}: {start} 35 €")
    pair((RequiredFact(day, "hours", "19:00"),), day + ": 19:00", day + ": 18:00", wrong_day + ": 19:00")
    pair((RequiredFact("2026-12-18", "hours", "19:00"),), "2026-12-18: 19:00", "2026-12-19: 19:00")
    pair((RequiredFact(name, "policy", no),), f"{name}: {no}", f"{name}: {yes}")
    for metadata in [dict(page=2), dict(revision=2), dict(doc_id="other"), dict(organization_id=""),
                     dict(valid_until="2025-01-01"), dict(source_kind="web"), dict(content="")]:
        result = evaluate(lang, (price,), statement, **metadata)
        assert not result["decision_covered"] and result["prompt_covered"]
        assert result["verdict"] == "fail"
    assert evaluate(lang, (price,), "unknown prose")["verdict"] == "unresolved"

