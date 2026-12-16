"""Regression tests for multilingual false booking confirmation guards (IT/EN/FR/DE/ES)."""

import pytest

from src.core.inbound.service import _claims_booking_completion


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        # Italian
        ("it", "Perfetto! La tua prenotazione è confermata per domani alle 20:00."),
        ("it", "Il tuo appuntamento è stato fissato per venerdì."),
        ("it", "La prenotazione risulta annullata come richiesto."),
        ("it", "Appuntamento spostato a giovedì alle 15:00."),
        # English
        ("en", "Great, your booking is confirmed for Friday at 8 PM."),
        ("en", "Your reservation has been booked under your name."),
        ("en", "The appointment was cancelled successfully."),
        ("en", "Your booking is rescheduled to next Tuesday."),
        # French
        ("fr", "Parfait, votre réservation est confirmée pour demain à 20h."),
        ("fr", "Votre rendez-vous a été annulé comme demandé."),
        ("fr", "La réservation a été déplacée à samedi."),
        ("fr", "Votre rendez-vous est reprogrammé à 14h30."),
        # German
        ("de", "Vielen Dank, Ihre Buchung ist bestätigt für morgen um 19 Uhr."),
        ("de", "Der Termin wurde storniert."),
        ("de", "Ihre Reservierung wurde verschoben auf Freitag."),
        ("de", "Ihre Buchung wurde für morgen um 19 Uhr bestätigt."),
        ("de", "Ihr Termin ist gebucht."),
        # Spanish
        ("es", "Perfecto, tu reserva está confirmada para mañana a las 21:00."),
        ("es", "Su cita ha sido cancelada correctamente."),
        ("es", "La reserva fue anulada según su solicitud."),
        ("es", "Tu cita está reprogramada para el lunes."),
    ],
)
def test_claims_booking_completion_detects_all_five_languages(lang, text):
    assert _claims_booking_completion(text) is True, f"Missed {lang} claim: {text}"


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        ("it", "Per verificare la disponibilità di una prenotazione, indicami data e orario."),
        ("en", "To request a booking, please tell us your preferred date and party size."),
        ("fr", "Pour demander une réservation, merci d'indiquer la date souhaitée."),
        ("de", "Für eine Reservierung nennen Sie uns bitte Datum und Uhrzeit."),
        ("es", "Para solicitar una reserva, indícanos fecha y hora."),
    ],
)
def test_claims_booking_completion_avoids_neutral_prompts(lang, text):
    assert _claims_booking_completion(text) is False, f"False positive in {lang}: {text}"
