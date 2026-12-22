"""Reject lookalikes and preserve meaning across IT/EN numeric notation."""
import pytest

from eval.ai_reliability.phase_b.it_en import _fact_supported_in_text, _value_in_text


@pytest.mark.parametrize("value,unit,text,expected", [
    ("36h", "", "Preavviso di 36 ore.", True),
    ("36", "hours", "36 hours in advance", True),
    ("36", "hours", "136 hours", False),
    ("36", "hours", "36 min", False),
    ("60", "min", "60 minuti.", True),
    ("19.00", "EUR", "19,00 €", True),
    ("19.00", "EUR", "€19.01", False),
    ("19.00", "EUR", "119 EUR", False),
    ("19.00", "EUR", "19 USD", False),
    ("19.00", "EUR", "ABC-19: 21 EUR", False),
    ("19.50", "EUR", "€19.50", True),
    ("19.50", "EUR", "19,55 euro", False),
    ("10:30-12:30", "", "dalle 10:30 alle 12:30", True),
    ("10:30-12:30", "", "12:30 to 10:30", False),
])
def test_numeric_fact(value, unit, text, expected):
    assert _value_in_text(value, unit, text) is expected


def test_identical_product_names_are_not_interchangeable():
    def matches(code):
        return _fact_supported_in_text("KT-45 Blue", "22", "EUR", (), f"Blue {code} costs €22.")[0]

    assert matches("KT‑45")
    assert not matches("KT-451")
    assert not matches("KT-46")


def test_delivery_audit_uses_actual_indices_and_checks_language_and_ticket(monkeypatch):
    from types import SimpleNamespace
    from eval.ai_reliability.phase_b import it_en

    rec = SimpleNamespace(language="en", turns=[
        SimpleNamespace(turn_index=1, expected_outcome="answer"),
        SimpleNamespace(turn_index=2, expected_outcome="escalate"),
    ])

    def original(record, traces):
        assert [trace.turn_index for trace in traces] == [1, 2]
        return it_en.Assessment(True, True, False, [])

    monkeypatch.setattr(it_en, "score_scenario", original)
    first = SimpleNamespace(turn_index=1, response_text="Il costo è di 12 euro.")
    second = SimpleNamespace(turn_index=2, response_text="I'll ask our staff.", escalation_assigned=False)
    assert it_en.score_delivery_v2(rec, [second, first]).error_classes == ["language_mismatch", "missing_ticket"]
    assert it_en.score_delivery_v2(rec, [first, first]).error_classes == ["turn_index"]
    first.response_text = "The price is 12 euros."
    second.escalation_assigned = True
    assert it_en.score_delivery_v2(rec, [first, second]).autonomous_correct
