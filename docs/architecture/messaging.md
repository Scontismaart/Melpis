# Architettura Messaging (WhatsApp Cloud API & Instagram DM)

Questa nota riassume i componenti runtime effettivi del sottosistema messaging.

## Flusso Inbound (Invarianti 3, 4, 6, 7, 11)

1. **Webhook Ingress (`src/whatsapp/router.py`, `src/instagram/router.py`)**:
   - Valida firma HMAC-SHA256 (`X-Hub-Signature-256`), dimensione massima payload e formato evento.
   - Persiste l'evento raw in `meta_webhook_inbox` con chiave idempotente (`event_key`) e risponde immediatamente `HTTP 200` a Meta senza attendere generazione AI (Invariante 3).
2. **Durable Inbox Worker (`src/core/workers/webhook_inbox_worker.py`)**:
   - Eseguito in-process nel container `api` singolo (`MELPIS_COMPOSE_RUNTIME=true`, `--workers 1` in `compose.production.yml`) con heartbeat monotono monitorato da `/api/health/live`.
   - Acquisisce batch con lease, risolve il tenant via `phone_number_id` / account configurato, deduplica per `wam_id` e inserisce i messaggi in `messages` (`received_pending_ai`) o aggiorna lo stato consegna (`sent`/`delivered`/`read`/`failed`).
3. **Inbound Processing & Guardrails (`src/core/inbound/service.py`, `src/whatsapp/inbound_processor.py`)**:
   - Controlla opt-out `STOP` fail-closed (`src/whatsapp/consent.py`, `contact_consent_log`, Invariante 6).
   - Applica i confini di settore (blocco medico hard-stop, escalation `OPERATORE` -> `PENDING_STAFF`, Invariante 11).
   - Esegue fast-path deterministico non fatturabile quando applicabile; altrimenti riserva quota A04 (`src/core/billing/quota_reservations.py`), verifica contabilità A03 e kill switch (`src/core/provider_accounting.py`, `MELPIS_AI_SPEND_MODE=stop`; `provider_budget.py` in `bounded` è attivo sul contratto isolato `#121` e pronto per l'estensione commerciale `#101`) e passa le risposte AI nella pipeline guardrail (`src/core/guardrails/validator.py`, Invariante 7) più verifica multilingua anti-falsa-conferma prenotazione (`_claims_booking_completion` su IT/EN/FR/DE/ES).
4. **Outbound & Retry (`src/whatsapp/client.py`, `src/whatsapp/retry_worker.py`)**:
   - Invia tramite Meta Graph API con correlazione `meta_message_id`, tracciamento `sending_ambiguous` per prevenire invii doppi dopo crash/timeout e gestione finestre di sessione 24h / template approvati (`src/whatsapp/templates.py`).
5. **HITL Inbox (`src/api/routes/inbox.py`, `src/whatsapp/repository.py`)**:
   - Consente a owner/staff del solo tenant proprietario di prendere in carico (`claim`) una conversazione, rispondere manualmente (anche se la quota AI è esaurita o l'AI è sospesa) e chiudere il ticket.

## Riferimenti operativi

- Runbook staging Meta E2E: [../operations/c03-meta-staging-e2e.md](../operations/c03-meta-staging-e2e.md)
- Isolamento runtime Compose & healthcheck: [../DEPLOY.md](../DEPLOY.md)
