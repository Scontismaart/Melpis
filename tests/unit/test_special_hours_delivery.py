"""Regression cases for customer-facing exception windows."""
from types import SimpleNamespace

import pytest

from src.core.ai_reliability.fact_contract import resolve_dates_tz_aware
from src.core.ai_reliability.runtime import _exception_matches


@pytest.mark.parametrize("text", ["31 décembre 2026", "31. Dezember 2026", "31 December 2026",
                                  "31 de diciembre de 2026", "31 dicembre 2026"])
def test_special_day(text):
    assert resolve_dates_tz_aware(text) == ["2026-12-31"]


@pytest.mark.parametrize("text,allowed", [
    ("Le 31 décembre 2026, nous serons ouverts de 08 h 30 à 15 h 00.", True),
    ("Bonjour, le 31 décembre 2026, nous serons ouverts de 08:30 à 15:00 pour les célébrations de la Saint‑Sylvestre. N’hésitez pas à nous contacter si vous avez d’autres questions.", True),
    ("Le 31 décembre 2026, nous serons ouverts de 08:30 à 15:00 pour la Saint‑Sylvestre. Réservation confirmée.", False),
    ("Il 31 dicembre 2026 siamo aperti dalle 08:30 alle 15:00.", True),
    ("Le 31 décembre 2025, nous serons ouverts de 08:30 à 15:00.", False),
    ("Il 30 dicembre siamo aperti dalle 08:30 alle 15:00.", False),
    ("Il 31 dicembre siamo aperti dalle 08:30 alle 15:00 e 16:00-20:00.", False),
    ("Il 31 dicembre non siamo aperti dalle 08:30 alle 15:00.", False),
    ("Le 31 décembre 2026, nous serons ouverts de 08:30 à 16:00.", False),
])
def test_special_hours_full_statement(text, allowed):
    facts = [SimpleNamespace(value="aperto 08:30-15:00 per San Silvestro")]
    assert _exception_matches(text, ("2026-12-31",), facts) is allowed
    assert not _exception_matches(text, ("2026-12-31",), facts + [SimpleNamespace(value="chiuso")])
    assert not _exception_matches(text, ("2026-12-31",), [SimpleNamespace(value="aperto 08:30-15:00 solo su appuntamento")])


def test_hours_preserve_holiday_identity():
    source = [SimpleNamespace(value="aperto 09:00-14:00 per Vigilia")]
    reply = "Il 24 dicembre 2026 siamo aperti dalle 09:00 alle 14:00 per la Vigilia."
    assert _exception_matches(reply, ("2026-12-24",), source)
    assert not _exception_matches(reply.replace("Vigilia", "Pasqua"), ("2026-12-24",), source)
