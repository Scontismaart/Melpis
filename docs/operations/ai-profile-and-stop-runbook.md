# Runbook — Profilo AI (`TEST` / `COMMERCIALE` / `ARRESTO`) e Contabilità

> **Stato default di sicurezza**: in tutte le configurazioni di esempio e in assenza di abilitazione esplicita, il profilo resta inattivo (`LLM_COST_POLICY=free_only`, `MELPIS_AI_SPEND_MODE=off`, `MELPIS_AI_REL_RUNTIME_V2=0`). Nessun valore economico commerciale è inventato nel codice o nei file di esempio.

## 1. I tre profili operativi

| Profilo | Variabili ambiente server | Autorizzazione | Ledger & Quote |
|---|---|---|---|
| **TEST (#121)** | `LLM_COST_POLICY=free_only`, `MELPIS_AI_SPEND_MODE=bounded`, permesso `OpenRouterPaidTest` del simulatore autenticato | Permesso server circoscritto (`_paid_test`, tenant sintetico, rotta allowlisted, cap esecuzione). Mai promuovibile a credenziale commerciale. | Ledger `#121` (`provider_attempt_runtime`, `provider_attempt_evidence`). Consumi separati dalle quote commerciali clienti. |
| **COMMERCIALE** | `LLM_COST_POLICY=commercial_bounded`, `MELPIS_AI_SPEND_MODE=bounded`, `OPENROUTER_COMMERCIAL_*` come in .env.production.example, `MELPIS_AI_GLOBAL_USD` e `MELPIS_AI_TENANT_USD_<UUID_HEX_MAIUSCOLO>` per ogni attività | Autorizzazione server-side per uso ordinario senza permessi per conversazione. Verifica: organizzazione & membership (ove applicabile), stato/periodo piano, entitlement, quota, sospensioni, cap economico tenant e globale, rotta EU ZDR verificata (`https://eu.openrouter.ai/api/v1`, `zdr=true`, `data_region=europe`, prezzi per token, `fallback_models=()`). | Stesso ledger `#121`, nessun ledger parallelo. Unità venduta (`quota_reservations` / `messages_used_this_period`) separata dai tentativi fatturabili (`provider_attempt_runtime`). |
| **ARRESTO (`stop`)** | `MELPIS_AI_SPEND_MODE=stop` | Blocca immediatamente ogni nuova generazione AI, incluse quelle già ammesse ma ancora prima dell'invio HTTP, su tutti i processi (API, worker, simulatore, Q&A, orchestratore, legacy). | Preserva ricevute tardive, riconciliazione, recovery, revoche (`STOP` opt-out), audit e operatività manuale staff. |

## 2. Come applicare l'ARRESTO globale (`stop`) su tutti i processi

1. **Impostare** `MELPIS_AI_SPEND_MODE=stop` nell'ambiente condiviso di produzione/staging (Compose `.env` / secret manager / orchestratore container).
2. **Riavviare o ricaricare** tutti i processi applicativi che condividono la configurazione (`api`, `worker`, `worker-recovery` / eventuali repliche) affinché `os.getenv("MELPIS_AI_SPEND_MODE")` legga `"stop"` in ogni processo.
   - **Verifica caching**: nessun modulo in `src/core/` memorizza in cache globale `MELPIS_AI_SPEND_MODE` o `LLM_COST_POLICY`; ogni controllo (`spend_mode()`, `is_stop_mode()`, `provider_accounting.open/begin/mark_dispatching/assert_http_admission`, `InboundProcessingService`) legge dinamicamente l'ambiente ad ogni operazione.
3. **Effetti dopo l’aggiornamento di ogni processo**:
   - Nuovi messaggi inbound AI: **0 chiamate provider**, **0 quote scalate**, escalation deterministica a `PENDING_STAFF` con risposta cliente di passaggio allo staff (nessun blocco silenzioso o conferma falsa).
   - Tentativi già aperti/ammessi ma prima della chiamata di rete: `mark_dispatching` e `assert_http_admission` negano la rete e marcano il tentativo come non inviato (`attempt_not_sent`).
   - Tentativi già in volo o con esito incerto: la prenotazione di budget (`budget_hold_usd`) **NON** viene rilasciata; il tentativo resta in sospeso finché il worker di recovery non riconcilia una ricevuta autorevole (`reconcile_commercial_openrouter_receipt` o `verify_openrouter_generation`), che continua a funzionare anche con `MELPIS_AI_SPEND_MODE=stop`.
   - `STOP` opt-out, dashboard, inbox manuale operatore, webhook Stripe e gestione abbonamenti restano pienamente operativi.

## 3. Preflight, bypass esclusi e privilegi DB

- **Bypass esclusi**:
  - `LLM_COST_POLICY=standard` è negato in `production`/`staging` (sia a startup guard sia a preflight sia a runtime).
  - `LLM_COST_POLICY=commercial_bounded` con `MELPIS_AI_SPEND_MODE=off` o assente è negato (`fail-closed`).
  - Modelli `:free`, rotte diverse dalla configurazione `OPENROUTER_COMMERCIAL_*`, endpoint non EU (`!= https://eu.openrouter.ai/api/v1`), assenza di flag ZDR (`zdr=true`, `data_region=europe`) o prezzi mancanti/non validi sono negati prima della rete.
  - I fallback automatici del router (`fallback_models`) sono svuotati (`()`) in modalità commerciale.
- In modalità commerciale bounded, preflight e avvio richiedono `MELPIS_AI_REL_RUNTIME_V2=1`, `MELPIS_AI_REL_GUARDRAILS_V2=1` e `MELPIS_AI_REL_STRIP_EXTRACT_ENV=1`.
- Verificare in commissioning i privilegi effettivi di ogni processo. Il controllo aggregato di spesa richiede visibilità globale delle due tabelle contabili. Nessun identificativo di organizzazione fornito dal client può autorizzare accesso ai dettagli di un altro tenant.

## 4. Recovery

Il ciclo di governance invoca `settle_next_commercial_receipt` anche in arresto, mantenendo la policy commerciale. Seleziona un tentativo con generation ID dopo almeno 30 secondi e controlla la corrispondenza della chiave. Recupera la ricevuta dal gateway regionale fuori dalla transazione. La riconciliazione verifica anche l’endpoint preciso.

Conservare la riserva in caso di esito incerto, ricevuta incompleta o conflitto. Un tentativo senza identificativo verificabile richiede indagine. Non ricreare una generazione per recuperare una ricevuta. Verificare l’avanzamento della coda e la compatibilità delle ricevute autentiche prima dell’abilitazione.
