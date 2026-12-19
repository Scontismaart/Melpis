# Melpis V1 · Riesame Codex del 18 dicembre 2026

Il riesame riguarda il worktree locale `codex/ai-reliability-phase-a` su `a8f589f1`, comprese le modifiche locali non registrate in Git. Integra il [dossier di Gemini](phase-a-final-review.md). Il riferimento per riprodurre le prove è il manifest locale `codex_final_sha256.json`. La sola base Git non contiene il candidato.

## Esito e perimetro

**Correzioni delle tre regressioni offline completate. Certificazione complessiva e rilascio commerciale sospesi.** L'OCR automatico resta sotto soglia, la qualità generativa reale non è misurata e il percorso commerciale AI ordinario con budget obbligatorio è ancora assente. La Fase B non è iniziata.

Nessuna spesa, invio a provider reali, modifica remota, pubblicazione o attivazione di flag in produzione. Le prove con V2 attiva usano configurazioni temporanee. I casi generativi sigillati restano esclusi.

## Tre regressioni V2

- **Revoca del consenso.** Il riconoscimento gestisce formule di cortesia e punteggiatura. La prova PostgreSQL attraversa entrambi i percorsi a quota esaurita, ripete il messaggio, verifica un solo evento e un solo audit, controlla il consenso effettivo e blocca il marketing prima del trasporto. L'annullamento di una prenotazione rimane distinto dalla revoca.
- **Tariffe.** Una parola condivisa fra varianti non basta. La verifica confronta nomi completi e codici, respinge codici discordanti e impedisce di estendere il prezzo a una seconda variante priva di riscontro. Una congiunzione interna al nome di listino resta valida. Con più opzioni si può chiedere un chiarimento. La prima prova pretendeva sempre il passaggio allo staff e per questo falliva. La regressione finale isola una sola tariffa simile, verifica il testo inviato, il ticket e il consumo di quota.
- **Chiusure straordinarie.** La risposta completa deve rispettare l'eccezione della data richiesta. Negazioni, orari aggiunti, giorno sbagliato e informazioni discordanti vengono respinti. Sono supportate anche date italiane con mese in lettere. Senza anno si usa la prossima occorrenza a partire dal giorno locale. Le abbreviazioni di una chiusura sono volutamente conservative.

## Verifica commerciale AI, issue #101

Il controllo in `src/core/provider_accounting.py` precede il dispatch. La configurazione Compose eredita l'ambiente. Non sono stati letti segreti né verificati valori di produzione.

| Modalità | Effetto verificato |
| --- | --- |
| `stop` o valore sconosciuto | Nega il dispatch. |
| `bounded` | Richiede il permesso di test e una rotta verificata. I limiti globale e del tenant devono coprire la prenotazione. Il profilo commerciale ordinario senza permesso viene negato. |
| `off` o variabile assente | Salta questo controllo di budget. Non è un interruttore di arresto. Restano gli altri controlli applicativi. |

Il simulatore autenticato `eu-bounded` usa un trasporto fittizio. Non autorizza l'uso del permesso di test per clienti reali. Per un futuro rilascio servono ancora un percorso commerciale distinto, limiti ed arresto verificati su quel percorso e un'autorizzazione separata per eventuali prove reali. Nessun cambiamento a listini o quote.

## Evidenze

I file indicati sono in [phase_a_closure](../../eval/ai_reliability/phase_a_closure/).

- `codex_closed_unit.xml` contiene 461 prove superate, incluse 45 aggiunte alle 416 del dossier.
- `codex_final_pg.xml` contiene 148 prove superate su PostgreSQL isolato, incluse le 128 del dossier, 8 revoche con replay, 2 prove su prezzi e orari e 10 controlli aggiuntivi su budget, contabilità e simulatore. Nessun errore o caso saltato. L'esecuzione intermedia da 144 non viene sommata. I due file `pg_container_lifecycle_*codex_final*.json` attestano la rimozione dei container.
- Le 9 sonde del riesame iniziale e i 9 casi indipendenti di `final_independent.xml` sono passati. Queste prove ripetono casi conosciuti, quindi non misurano la qualità generativa su un campione cieco nuovo.
- `codex_ocr.jsonl` registra il fallimento della prova separata OCR (uscita 1). Righe complete 48/48 native e 21/24 scansionate (87,5% contro il 98% richiesto). I casi residui sono `tarifs` e `planes`. Nessuna correzione lessicale costruita sui dati di verifica. In V2 le scansioni richiedono revisione e sostituzione con testo controllato secondo il [kit operativo](d02-beta-onboarding-kit.md). Il sigillo storico OCR è invariato. Il riconoscimento automatico rimane non certificato.
- `codex_final_bench.json` contiene 3.600 query su dati sintetici. Per `app_exact_code_regex` i due gruppi da 100 e 4.000 chunk hanno entrambi hit@3 e copertura del 100%, senza risultati di altri tenant osservati. Le latenze p50 sono 4,67 e 15,54 ms, le p95 sono 20,04 e 53,71 ms. L'host eseguiva anche altri controlli, quindi non è un confronto prestazionale a parità di carico con Gemini. Il contatore di isolamento del confronto FTS è costante nel runner ed è escluso da questa conclusione.
- `git diff --check`, controllo di ambito tenant e validazione Compose produzione e profilo jobs con valori fittizi superati. Graphify aggiornato con 19.049 nodi e 47.371 archi. Il parser SQL opzionale è assente, quindi 124 file SQL non contribuiscono al grafo.

## Riproduzione

Usare PowerShell nella radice del worktree, con `$py` impostato sul runtime locale già predisposto, modello di embedding locale e immagine Docker già presente. I controlli indipendenti sono ora integrati nel repository (`scripts/run_phase_a_probes.py` e `tests/unit/test_phase_a_independent_probes.py`) senza modificare gli artefatti storici di `codex_final_sha256.json`. Ogni comando va valutato con il proprio codice di uscita.

```powershell
$env:PYTHONPATH="$PWD"
$env:HF_HUB_OFFLINE='1'; $env:TRANSFORMERS_OFFLINE='1'
# 1. Suite unitaria consolidata (output distinto dallo storico codex_closed_unit.xml)
& $py -m pytest -q --tb=short --junitxml=eval/ai_reliability/phase_a_closure/repro_unit_suite.xml tests/unit/test_inbound_processing_service.py tests/unit/test_b02_safe_extraction.py tests/unit/test_pypdf_security_worker.py tests/unit/test_abis_chunk_limits.py tests/unit/test_abis_decisions.py tests/unit/test_abis_page_layout.py tests/unit/test_abis_scorer.py tests/unit/test_abis_workers.py tests/unit/test_ai_reliability_ab_security.py tests/unit/test_ai_reliability_phase_a.py eval/ai_reliability/v2/test_projection.py tests/unit/test_b02_retrieval_contract.py tests/unit/guardrails tests/unit/test_inbound_processor_orchestrator.py tests/core/test_rag_context.py tests/unit/test_phase_a_closure_beyond_rag.py tests/unit/test_calendar_availability_contract.py tests/unit/test_calendar_connection_lifecycle.py tests/unit/test_calendar_production_readiness.py tests/unit/test_cost_policy.py tests/unit/test_release_preflight.py tests/unit/test_release_containers.py tests/unit/test_health_probes.py tests/unit/test_sandbox_policy.py tests/unit/test_meta_webhook_security.py tests/core/billing/test_plans_pricing.py (Get-ChildItem tests/unit/test_final*.py).FullName
# 2. Suite PostgreSQL isolata (output distinto dallo storico codex_final_pg.xml)
& $py scripts/run_phase_a_closure_pg.py --mode pytest --pg-session-user-postgres --timeout 1500 --junit repro_pg_suite.xml tests/core/test_final_consent.py tests/core/test_phase_a_closure_postgres.py tests/core/documents/test_b02_publication_postgres.py tests/core/documents/test_b02_replacement_postgres.py tests/core/documents/test_b02_cache_and_quota_postgres.py tests/core/documents/test_b02_file_quota_postgres.py tests/core/bookings/test_inbound_worker_provenance_postgres.py tests/unit/billing/test_quota_reservations.py tests/whatsapp/test_c03_meta_offline_e2e.py tests/whatsapp/test_consent.py tests/whatsapp/test_apply_status_update.py tests/core/billing/test_suspension.py tests/core/billing/test_trial_quota.py tests/core/test_provider_budget.py tests/core/test_provider_accounting.py::test_stop_after_admission_blocks_any_dispatch tests/core/test_provider_accounting.py::test_context_denies_expired_trial_and_accounting_hold tests/core/test_provider_accounting.py::test_past_due_billing_denies_new_provider_dispatch tests/core/test_provider_accounting.py::test_database_admission_failure_never_reaches_transport tests/core/test_provider_accounting.py::test_unknown_cost_keeps_measured_tokens_and_recovery_cannot_invent_price tests/core/test_provider_accounting.py::test_waiting_dispatch_rechecks_message_state_before_provider_call tests/core/test_provider_accounting.py::test_context_denies_cross_tenant_membership_and_invalid_entitlements 'tests/core/test_openrouter_121_app_recovery.py::test_openrouter_recovery_through_authenticated_simulator[eu-bounded]'
# 3. Benchmark RAG/EXPLAIN con isolamento misurato e negativi cross-tenant
& $py scripts/run_phase_a_closure_pg.py --mode bench --bench-out repro_rag_bench.json
# 4. Prova OCR indipendente (uscita 1 attesa: soglia 98% non raggiunta, baseline 48/48 native e 21/24 scan)
& $py -X utf8 eval/ai_reliability/independent/run.py | Set-Content -Encoding utf8 eval/ai_reliability/phase_a_closure/repro_ocr.jsonl
# 5. Le 9 sonde + 9 test indipendenti integrati nel repo (codici di uscita distinti)
& $py scripts/run_phase_a_probes.py --json-out eval/ai_reliability/phase_a_closure/repro_probes.json
& $py -m pytest -q --tb=short tests/unit/test_phase_a_independent_probes.py --junitxml=eval/ai_reliability/phase_a_closure/repro_independent.xml
```

