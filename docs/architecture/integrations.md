# Architettura Integrazioni Esterne

Questa nota descrive i connettori esterni attivi nel perimetro V1 e i loro confini di sicurezza/autorità.

## 1. Google Calendar (`src/core/calendar/`)

- **Autenticazione & Isolamento**: OAuth 2.0 Web flow protetto da `oauth_start_owner` (`src/core/auth/oauth_state.py`, ruolo `owner` + MFA recente + stato legato a organizzazione e sessione). I token sono cifrati a riposo (`TOKEN_ENCRYPTION_KEY`) e gestiti con `connection_epoch` per invalidare immediatamente connessioni revocate o sostituite.
- **Scope richiesti**: `https://www.googleapis.com/auth/calendar.events` e `https://www.googleapis.com/auth/calendar.events.freebusy`.
- **Modelli di autorità prenotazioni (`src/core/calendar/connection.py`)**:
  - `internal`: politica locale autorevole; Google non abilita conferme automatiche.
  - `internal_calendar_sync`: politica locale autorevole + sincronizzazione asincrona idempotente verso Google.
  - `google_authoritative`: la prenotazione locale resta `in_attesa` finché non sono verificati sia `free/busy` sia la rilettura dell'evento creato con prova di ownership/revisione/epoch. Qualsiasi errore o incertezza del provider fallisce chiuso (`unknown`, mai "libero").
- **Runbook staging**: [../operations/b01-google-staging-e2e.md](../operations/b01-google-staging-e2e.md)

## 2. Booking Engine & Connettori Prenotazione (`src/core/bookings/`, `src/core/integrations/`)

- **Perimetro V1**: conferma automatica consentita solo dove esplicitamente abilitata per settore compatibile (ristorazione con policy/catalogo pubblicati e C2.4 fencing); settori estetici/hotel in modalità handoff salvo opt-in esplicito futuro; settore medico hard-blocked (solo escalation a operatore umano).
- **Connettori esterni (`src/api/routes/integrations.py`, `src/api/routes/airtable.py`)**: configurazione protetta da ruolo `owner`, validazione schema e verifica webhook con isolamento `organization_id`. Nessun output LLM invoca direttamente mutazioni esterne (Invariante 5).

## 3. Billing Stripe (`src/core/billing/`)

- **Checkout & Portal (`src/core/billing/routes.py`)**: riservati al titolare (`owner`) con MFA recente (`require_mfa`), chiave di idempotenza lato client e 3 piani mensili canonici (`starter`, `pro`, `business`).
- **Webhook (`src/core/billing/webhook_handler.py`, `src/core/billing/suspension.py`)**: verifica firma `STRIPE_WEBHOOK_SECRET`, ordinamento deterministico (`stripe_event_created`, `stripe_event_id`), conservazione del periodo pagato residuo su fallimento rinnovo anticipato, blocco AI fail-closed alla scadenza di `current_period_end` lasciando sempre accessibili dashboard e operazioni manuali.

## 4. Provider AI & Accounting (`src/core/ai_providers.py`, `src/core/provider_accounting.py`, `src/core/provider_budget.py`)

- Ogni generazione AI passa per riserva/lease transazionale A03 e controllo kill switch globale (`MELPIS_AI_SPEND_MODE=stop`) con riconciliazione obbligatoria su ricevuta provider (Invariante 8).
- In Fase A (`free_only`), `MELPIS_AI_SPEND_MODE=off` consente il profilo gratuito e `MELPIS_AI_SPEND_MODE=bounded` applica i cap USD globale/per-tenant serializzati su PostgreSQL (`pg_advisory_xact_lock(101, 121)`) al contratto isolato `#121` (`paid-test`); l'estensione alle route commerciali a pagamento è subordinata al GO di `#101`.

## 5. Storage & Backup (`scripts/backup_supabase_r2.sh`, `src/core/backup/drill.py`)

- **Supabase PostgreSQL + pgvector**: stato applicativo, tenant, messaggi, chunk RAG ed embedding `vector(384)` con indice HNSW. I PDF originali non vengono conservati dopo l'estrazione.
- **Cloudflare R2 (regione EU)**: esclusivamente backup cifrati (`melpis-backups-eu`, token least-privilege senza permesso di cancellazione) e journal GDPR indipendente v5 su bucket separato. Dettaglio empirico in [../operations/rag-storage-r2-analysis.md](../operations/rag-storage-r2-analysis.md).
