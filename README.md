# whatsapp-ai-responder

Risponditore WhatsApp AI multi-tenant: un SaaS che risponde automaticamente ai messaggi dei clienti via LLM, con guardrails, inbox con intervento umano (HITL), automazione delle recensioni Google, prenotazioni, wizard di onboarding, funzioni GDPR e supporto multilingua (it/en/fr/de/es).

Il prodotto permette a ogni tenant di collegare i propri canali WhatsApp e Instagram e di far gestire le conversazioni a un team di agenti LLM, configurato sulla base delle conoscenze aziendali (documenti indicizzati in RAG), con classificazione dell'intento, limiti di lunghezza della risposta, cache semantica delle FAQ e possibilità di escalation al gestore umano. Il tutto è gestito da una dashboard web (FastAPI + vanilla JS) con login, fatturazione Stripe, sync Google Calendar e revisione delle conversazioni.

## Architettura

In produzione (`compose.production.yml`, singolo VPS europeo Ubuntu 24.04) il sistema è composto da 5 servizi (+ encoder condiviso opzionale via `compose.inf01.candidate.yml`):

- **caddy** — unico servizio esposto (porte 80/443): TLS automatico, header di sicurezza, log redatti e proxy same-origin verso `web` e `api`.
- **web** — Nginx: serve landing, dashboard `/app/` e pagine legali renderizzate da `.runtime/legal.env` senza accesso ai segreti applicativi o a Valkey.
- **api** — FastAPI (`--workers 1`, `MELPIS_COMPOSE_RUNTIME=true`): REST API, webhook WhatsApp/Instagram/Stripe, Google OAuth e loop asincroni in-process per inbox durabile, inbound, retry/Calendar e governance outbox.
- **supervisor** (`--profile jobs`) — rete di sicurezza indipendente con secret file dedicato (`.runtime/supervisor.dsn`): libera i claim stale (reaper) anche se il processo API viene riavviato.
- **valkey** — rate limiting su rete interna isolata `cache_private`, utente non privilegiato e persistenza AOF.

In sviluppo locale (`docker-compose.yml`), i launcher standalone (`run_inbound_processor.py`, `run_retry_worker.py`) restano disponibili separatamente ma non vanno affiancati al Compose di produzione.

Il database è **Supabase Postgres 17** (regione UE) con estensione **pgvector**. Il profilo di lancio corrente (`LLM_COST_POLICY=free_only`) ammette solo modelli verificati su **Groq FREE** o **OpenRouter `:free` ZDR**, senza fallback a pagamento (il profilo AI commerciale con cap globale/tenant e kill switch è in preparazione nella #101). Meta opera in sandbox/allowlist fino al GO operativo. L'immagine Docker gira con utente **non-root**.

## Setup sviluppo

Prerequisiti: **Python 3.12**, **Docker Desktop** (per PostgreSQL locale) e **Node.js** (lint e test frontend).

Prima di configurare i provider, creare e attivare un ambiente virtuale Python
3.12, eseguire esplicitamente `python scripts/bootstrap_reviewed_pip.py`, poi
installare con `python scripts/reviewed_runtime.py install`.
Il comando genera una derivata interna della wheel ufficiale CrewAI 1.15.4,
verifica gli hash e preserva l'extra LiteLLM, usando MCP 1.30.0. Non usare
direttamente `pip install -r requirements.txt`: il vincolo MCP upstream non
ammette il fix. La derivata non è una release o approvazione di compatibilità
di CrewAI. [Provenienza, audit e aggiornamento](docs/REVIEWED-RUNTIME.md).

1. Copiare `.env.example` in `.env` e compilare le variabili richieste. In particolare:
   - `ENCRYPTION_KEY`: generare una chiave Fernet con `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
   - `META_APP_SECRET` e `META_VERIFY_TOKEN`: obbligatorie per il webhook WhatsApp; senza di esse l'app parte comunque ma il webhook non viene montato e Meta non può raggiungerti.
2. Migrazioni database: i file SQL in `src/core/db/migrations/` si applicano in ordine via `psql`; il workflow CI `.github/workflows/migrations.yml` mostra il pattern esatto. Vengono applicati anche `src/whatsapp/schema.sql`, `src/core/db/schema.sql` e `src/core/db/triggers.sql`.
3. Esecuzione locale: `uvicorn src.api.main:app --reload --no-proxy-headers --no-access-log`.
4. Stack completo con Docker: `docker compose --profile dev up -d` (il profilo `dev` aggiunge `postgres-dev` per lo sviluppo locale).

## Test

Suite completa su Windows:

```
$env:PYTHONUTF8=1; python -m pytest -q
```

Su Unix: `PYTHONUTF8=1 python -m pytest -q`. Alcuni test richiedono Docker (Postgres via testcontainers). Check di sintassi JS della dashboard: `node --check web/app.js`.

## Deploy

- `docs/DEPLOY.md` — deploy su singolo VPS europeo con Docker Compose, preflight staging/produzione, rollback e verifiche esterne.
- `docs/CHECKLIST-LANCIO-DEFINITIVA.md` — checklist delle verifiche pre-lancio.

## Documentazione

- `docs/DEPLOY.md` — deploy con immagini immutabili `@sha256` e Caddy TLS.
- `docs/CHECKLIST-LANCIO-DEFINITIVA.md` — checklist delle verifiche pre-lancio.
- `docs/GUARDRAILS.md` — controlli di qualità e sicurezza sulla risposta (intent classifier, validatore post-LLM, cache FAQ, A/B test prompt).
- `docs/SETUP-INSTAGRAM.md` — setup del canale Instagram DM riusando la stessa app Meta del WhatsApp Cloud API.
- `docs/SMOKE-ONBOARDING.md` — smoke test manuale e guida onboarding beta.

## Note sicurezza

I segreti vanno solo nel file `.env`, che è in `.gitignore` ed escluso dall'immagine. Non committare chiavi reali. Il profilo di lancio ammette soltanto i modelli Groq elencati dal controllo costo; l'operatore deve verificare account FREE e condizioni dei dati prima di abilitarlo.
