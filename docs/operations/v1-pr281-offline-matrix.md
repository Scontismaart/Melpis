# Melpis V1 · Matrice di chiusura offline della PR #281

Riferimenti di accettazione [#101](https://github.com/Scontismaart/Melpis/issues/101), backlog V1, ADR-006 e richieste trasferite. La base a8f589f1 comprende già la PR #280. Associare i risultati CI alla revisione esatta su GitHub e le prove locali alla revisione con cui sono state eseguite.

A indica evidenza riutilizzata. B indica lavoro eseguibile localmente. C separa prove locali e commissioning. D richiede servizi effettivi. E richiede decisioni o validazioni del titolare e dei professionisti. F indica un miglioramento rinviabile.

| Ambito | Classe | Evidenza e criterio di completamento |
|---|---|---|
| A01–A02, accesso beta | B/C | Test di onboarding, revoca membership con sessione attiva e secondo tenant in test_onboarding_security_concurrency_101.py. Verificare roster, conferma email e ruoli distribuiti sul target. |
| A03, #121 | A | Conservare la prova storica del singolo tentativo sintetico e il suo contratto. Nessuna estensione implicita ad altri modelli o chiavi. |
| A03, A04, budget e piano | B | test_commercial_ai_accounting_postgres.py verifica conflitto sull’ultima unità, cap condiviso, stop, ricevuta regionale, replay e costi non riconciliati. Verificare la consegna anche con test_phase_b_application_postgres.py. |
| A05, isolamento e dipendenze | B/C | Controllo tenant, Gitleaks sulla storia completa, audit e build CI. Ripetere sulla release. Per #271 ritirare la mitigazione meteorjson prima del 31 maggio 2027 con sostituzione revisionata. |
| A06, #91 | A/C | Conservare le evidenze di export, cancellazione e retention. Verificare cookie, privilegi, Valkey, disposizione delle prove A3 e provider effettivi sul target. |
| B01, #196, Calendar | B/D | Concorrenza PostgreSQL, idempotenza e conferme multilingue. Ripetere sul runtime distribuito con due richieste concorrenti, revoca, crash, readback e notifiche. Verificare un solo vincitore. |
| B02, PDF e RAG | B | test_phase_a_closure_postgres.py e test_ocr_review_dashboard_flow.py. Vietare prezzi da scansioni non verificate, consentire sostituzione e reindicizzazione. Non dichiarare superata la soglia OCR automatica. |
| B02, #96/#97, capacità | C/E | Matrice decimale inattiva e test_document_matrix_101_offline.py. Il limite operativo resta 20 MiB. Dopo benchmark e GO coordinare proxy, API, worker e SQL066 per i livelli superiori. Quota trial da approvare. |
| Originali R2 | C | test_r2_originals_contract.py esercita client S3 simulato, caricamento, rilettura, sostituzione, eliminazione e isolamento. Prima dell’attivazione integrare client reale, gestione orfani, cancellazione massiva, retention, export e restore. Il solo flag senza client è bloccato. |
| B03–B04, risposte e dashboard | B/C | Runtime e guardrail V2 obbligatori all’avvio commerciale. Verificare anche la configurazione distribuita, i testi finali, i passaggi allo staff e le cinque lingue. |
| C01, Supabase | A/D | Riutilizzare #96. Sul target verificare certificato TLS, identità, ruoli API/worker, sessione effettiva, schema Production e migrazioni coerenti con release e journal v5. |
| C02, #97 | C/D | Preflight e configurazioni locali. Restano host, HTTPS, quattro recapiti, backup cifrato, restore, monitoraggio, capacità e prove dei privilegi. |
| C03, #98 | C/D | test_c03_meta_offline_e2e.py e test Calendar. Restano account autorizzati, webhook pubblici, consenso, gestione revoche, permessi, termini ed evidenze autentiche. |
| C04, #99 | B/D | test_webhook_ordering.py, test_stripe_101_offline_matrix.py, test_stripe_trial_retirement.py e test di firma, Checkout e sospensione. Sul target verificare retry HTTPS, protezione dei trial storici, portale e parità dei tre mensili Test/Live. GO Live distinto. |
| C05, #100 | C/E | test_c05_legal_parity_101.py verifica rendering e placeholder. Richiedere identità, testi, retention, sub-responsabili, imposte, fatturazione e conformità. Provare gli adeguamenti conseguenti, incluso recesso distinto da cancellazione e prova dell’adesione. Nessun ampliamento al sanitario. |
| D01, #101 | B/D | Eseguire CI sul commit integrato, desktop/mobile, verifica release e prove operative. Non abilitare la beta con P0 residui. |
| D02, #102 | C/D | Kit e metriche SQL sintetiche. Solo dopo #101 attivare 3–5 attività autorizzate e monitorare costi, errori ed escalation. |
| Qualità generativa | C/D | Consultare phase-b-astra-procedure.md. Il simulatore è utile per strumentazione e rubriche. La percentuale di qualità richiede il percorso reale con modelli autorizzati e casi indipendenti. |
| Miglioramenti ulteriori | F | Ottimizzazione OCR oltre la gestione assistita, nuovi indici o servizi solo in presenza di problemi misurati. |

## Limiti delle prove

La simulazione dei provider non dimostra l’autenticità delle ricevute. Il catalogo regionale deve identificare senza ambiguità modello, fornitore e tag. I cataloghi pubblici possono omettere il relativo UUID. Un ID esplicito discordante blocca l’invio e la ricevuta deve sempre riportare l’UUID approvato. Prima delle generazioni verificare sul workspace reale ZDR, assenza di Safety Retention, log e archiviazione temporanea, massimi fatturabili e costi accessori.

I test con prezzi sintetici attestano il comportamento delle protezioni. Non consentono di stimare il margine dei piani senza volumi e consumi reali.
