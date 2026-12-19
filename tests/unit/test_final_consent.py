import pytest

from src.core.ai_reliability.fact_contract import is_safe_opt_out


@pytest.mark.parametrize("text", [
    "STOP, grazie", "Stop alle promozioni", "STOP! Grazie mille", "Stop,grazie!", "Per favore, STOP!", "STOP. Thanks",
    "Basta messaggi promozionali", "Basta con i messaggi, grazie!", "BASTA!",
    "Disiscrivimi, grazie.",
])
def test_explicit_revocation(text):
    assert is_safe_opt_out(text)


@pytest.mark.parametrize("text", [
    "Basta un tavolo per due", "Annulla prenotazione", "Stop tagli",
    "Per favore, cancella il mio appuntamento", "Non basta, grazie",
])
def test_not_a_revocation(text):
    assert not is_safe_opt_out(text)
