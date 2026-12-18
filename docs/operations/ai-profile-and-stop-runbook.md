# Runbook — Profilo AI (`TEST` / `COMMERCIALE` / `ARRESTO`) e Contabilità

> **Stato default di sicurezza**: in tutte le configurazioni di esempio e in assenza di abilitazione esplicita, il profilo resta inattivo (`LLM_COST_POLICY=free_only`, `MELPIS_AI_SPEND_MODE=off`, `MELPIS_AI_REL_RUNTIME_V2=0`). Nessun valore economico commerciale è inventato nel codice o nei file di esempio.

## 1. I tre profili operativi

| Profilo | Variabili ambiente server | Autorizzazione | Ledger & Quote |
|---|---|---|---|
| **TEST (#121)** | `LLM_COST_POLICY=free_only`, `MELPIS_AI_SPEND_MODE=bounded`, `MELPIS_OPENROUTER_PAID_TEST=1` | Permesso server circoscritto (`_paid_test`, tenant sintetico, rotta allowlisted, cap esecuzione). Mai promuovibile a credenziale commerciale. | Ledger `#121` (`provider_attempt_runtime`, `provider_attempt_evidence`, `ai_usage_ledger`). Consumi separati dalle quote commerciali clienti. |
| **COMMERCIALE** | `LLM_COST_POLICY=commercial_bounded`, `MELPIS_AI_SPEND_MODE=bounded`, `MELPIS_COMMERCIAL_AI_ROUTES_JSON=<routes>` + `MELPIS_AI_GLOBAL_MONTHLY_USD` + `MELPIS_AI_DEFAULT_TENANT_USD` (o cap tenant persistito) | Autorizzazione server-side per uso ordinario senza permessi per conversazione. Verifica: organizzazione & membership (ove applicabile), stato/periodo piano, entitlement, quota, sospensioni, cap economico tenant e globale, rotta EU ZDR verificata (`https://eu.openrouter.ai/api/v1`, `zdr=true`, `data_region=europe`, prezzi per token, `fallback_models=()`). | Stesso ledger `#121`, nessun ledger parallelo. Unità venduta (`quota_reservations` / `messages_used_this_period`) separata dai tentativi fatturabili (`provider_attempt_runtime`). |
| **ARRESTO (`stop`)** | `MELPIS_AI_SPEND_MODE=stop` | Blocca immediatamente ogni nuova generazione AI, incluse quelle già ammesse ma ancora prima dell'invio HTTP, su tutti i processi (API, worker, simulatore, Q&A, orchestratore, legacy). | Preserva ricevute tardive, riconciliazione, recovery, revoche (`STOP` opt-out), audit e operatività manuale staff. |

## 2. Come applicare l'ARRESTO globale (`stop`) su tutti i processi

1. **Impostare** `MELPIS_AI_SPEND_MODE=stop` nell'ambiente condiviso di produzione/staging (Compose `.env` / secret manager / orchestratore container).
2. **Riavviare o ricaricare** tutti i processi applicativi che condividono la configurazione (`api`, `worker`, `worker-recovery` / eventuali repliche) affinché `os.getenv("MELPIS_AI_SPEND_MODE")` legga `"stop"` in ogni processo.
   - **Verifica caching**: nessun modulo in `src/core/` memorizza in cache globale `MELPIS_AI_SPEND_MODE` o `LLM_COST_POLICY`; ogni controllo (`spend_mode()`, `is_stop_mode()`, `provider_accounting.open/begin/mark_dispatching/assert_http_admission`, `InboundProcessingService`) legge dinamicamente l'ambiente ad ogni operazione.
3. **Effetti immediati garantiti**:
   - Nuovi messaggi inbound AI: **0 chiamate provider**, **0 quote scalate**, escalation deterministica a `PENDING_STAFF` con risposta cliente di passaggio allo staff (nessun blocco silenzioso o conferma falsa).
   - Tentativi già aperti/ammessi ma prima della chiamata di rete: `mark_dispatching` e `assert_http_admission` negano la rete e marcano il tentativo come non inviato (`attempt_not_sent`).
   - Tentativi già in volo o con esito incerto: la prenotazione di budget (`budget_hold_usd`) **NON** viene rilasciata; il tentativo resta in sospeso finché il worker di recovery non riconcilia una ricevuta autorevole (`reconcile_commercial_openrouter_receipt` o `verify_openrouter_generation`), che continua a funzionare anche con `MELPIS_AI_SPEND_MODE=stop`.
   - `STOP` opt-out, dashboard, inbox manuale operatore, webhook Stripe e gestione abbonamenti restano pienamente operativi.

## 3. Preflight, bypass esclusi e privilegi DB

- **Bypass esclusi**:
  - `LLM_COST_POLICY=standard` è negato in `production`/`staging` (sia a startup guard sia a preflight sia a runtime).
  - `LLM_COST_POLICY=commercial_bounded` con `MELPIS_AI_SPEND_MODE=off` o assente è negato (`fail-closed`).
  - Modelli `:free`, rotte non elencate in `MELPIS_COMMERCIAL_AI_ROUTES_JSON`, endpoint non EU (`!= https://eu.openrouter.ai/api/v1`), assenza di flag ZDR (`zdr=true`, `data_region=europe`) o prezzi mancanti/non validi sono negati prima della rete.
  - I fallback automatici del router (`fallback_models`) sono svuotati (`()`) in modalità commerciale.
- **Privilegi DB per visibilità budget globale senza esposizione cross-tenant**:
  - Le tabelle `provider_attempt_runtime` e `provider_attempt_evidence` (migrazione `061_provider_attempt_fencing.sql`) hanno RLS attiva con policy `USING (FALSE)` e `REVOKE ALL` per `PUBLIC`, `anon`, `authenticated`.
  - Solo il ruolo backend controllato (`service_role` con `BYPASSRLS`, usato esclusivamente dal layer `provider_budget.py` / `billing_repo.py` con aggregati `SUM(...)` senza ritorno di righe o payload di altri tenant) legge il totale mensile globale e per-tenant. Nessun endpoint o query utente può enumerare i tentativi o i costi di altri tenant.
  - Il checker statico `scripts/check_tenant_scoping.py` verifica l'impronta SHA-256 della sola funzione autorizzata `src/core/provider_budget.py::reserve_dispatch`.

## 4. Recovery dopo crash o ricevute anomale

- **Timeout / errore di rete / crash dopo dispatch**: il tentativo resta `budget_hold_usd > 0` con evento `provider_failure_uncertain`. Non rilasciare mai la riserva senza conferma autorevole.
- **Ricevuta tardiva valida**: `BillingRepository.reconcile_commercial_openrouter_receipt` (o `verify_openrouter_generation`) verifica `generation_id`, modello, endpoint EU e costo decimale, aggiorna il consuntivo in modo idempotente e rilascia solo l'eccedenza della riserva.
- **Ricevuta superiore alla riserva o incongrua (`OpenRouterCostConflict`)**: registra evidenza `provider_failure_uncertain` con `provider_cost_conflict=true`, conserva la riserva bloccata (non rilascia credito fittizio) e segnala per revisione operativa.
