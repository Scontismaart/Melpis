"""Single-day schedules through both the request parser and evidence boundary."""
import pytest

from src.core.guardrails.validator import EsitoValidazione
from tests.unit.test_it_en_runtime_delivery import prepare


@pytest.mark.asyncio
@pytest.mark.parametrize("question,answer,row", [
    ("What are your opening hours on Saturday?", "Our opening hours on Saturdays are from 10:00 to 15:30.",
     "MX3 | Market | 10:00-15:30 | Sat-Sun"),
    ("Passerei domenica, quali sono gli orari della piscina?",
     "Certo! La nostra piscina è aperta la domenica dalle 10:00 alle 15:30. Buona giornata!",
     "MS24 | Piscina | 10:00-15:30 | Sat-Sun"),
    ("Che orario fate il 25 dicembre 2027 per Natale?",
     "Il 25 dicembre 2027, per la festività di Natale, il nostro centro sarà aperto dalle 10:00 alle 15:30.",
     "2027-12-25: 10:00-15:30"),
    ("What are the store hours on April 12, 2027?", "The store will be open on April 12, 2027 from 10:00 to 15:30.",
     "2027-04-12: 10:00-15:30"),
    ("Che orario fate il 4 marzo 2027?", "Il 4 marzo 2027 la nostra apertura è dalle 10:00 alle 15:30.",
     "2027-03-04: 10:00-15:30"),
])
async def test_single_window(monkeypatch, question, answer, row):
    ev = await prepare(monkeypatch, question, row)
    assert ev and ev.validate(EsitoValidazione("none", answer)).azione == "none"
    for other in (answer.replace("15:30", "15:31"), answer.replace("10:00", "15:30"),
                  answer + " Also Monday.", answer + " Your booking is confirmed.",
                  "Closed. " + answer, "Solo su prenotazione. " + answer,
                  answer.replace("Saturdays", "Sundays").replace("domenica", "sabato").replace("2027", "2028")):
        assert ev.validate(EsitoValidazione("none", other)).azione == "block"
    ev = await prepare(monkeypatch, question, row, row.replace("10:00", "11:00"))
    assert ev.validate(EsitoValidazione("none", answer)).azione == "block"


@pytest.mark.asyncio
async def test_exception_wins_and_ambiguous_locations_block(monkeypatch):
    question = "What are your Saturday opening hours?"
    row = "MX3 | Market | 10:00-15:30 | Sat-Sun"
    for second in ("2027-01-02: 11:00-12:00", "MX4 | Museum | 11:00-12:00 | Sat-Sun"):
        ev = await prepare(monkeypatch, question, row, second)
        response = "We are open on Saturday from 10:00 to 15:30."
        assert ev.validate(EsitoValidazione("none", response)).azione == "block"


@pytest.mark.asyncio
@pytest.mark.parametrize("question,row,answer,localized", [
    ("What are your Saturday opening hours?", "LM2 | Library | 07:00-14:00 | Sat-Sun",
     "Siamo aperti sabato dalle 07:00 alle 14:00.", "On Saturday our opening hours are 07:00 to 14:00."),
    ("Che orari fate il 5 aprile 2027?", "2027-04-05: 07:00-14:00",
     "On April 5, 2027 we are open from 07:00 to 14:00.", "Il 5 aprile 2027 siamo aperti dalle 07:00 alle 14:00."),
])
async def test_localize_only_verified_window(monkeypatch, question, row, answer, localized):
    ev = await prepare(monkeypatch, question, row)
    result = ev.validate(EsitoValidazione("none", answer))
    assert (result.azione, result.testo) == ("trim", localized)
    assert ev.validate(EsitoValidazione("block", answer)).azione == "block"
    assert ev.validate(EsitoValidazione("none", answer.replace("14:00", "15:00"))).azione == "block"
