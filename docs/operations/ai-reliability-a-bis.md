# Melpis · A-bis · 17 dicembre 2026

**Decisione CTO — candidato sperimentale, rilascio bloccato.** Base Git a8f589f1, worktree codex/ai-reliability-phase-a. Nessun provider reale, spesa o modifica infrastrutturale persistente. Esperimenti disattivati di default. Archivio v1 esterno al repository in ~/.codex/melpis-ab20261217180503/v1.tar con hash. Non distribuire il worktree come pacchetto di produzione. Le fixture di valutazione non sono contenuti applicativi.

## Interventi

- Il valutatore v2 usa una grammatica chiusa, controlla valore, soggetto, unità, qualificatori e provenienza e lascia in revisione il testo non classificabile. La suite contiene controlli positivi, negativi e prosa libera in cinque lingue.
- I due worker con flag v2 passano il tenant al validatore e ricontrollano le risposte dalla cache anche senza quota. La query di ricerca restituisce l'organizzazione dalla riga filtrata. Nei percorsi sperimentali la provenienza assente viene respinta. Le modalità alternative spengono la cache semantica precedente. La nuova cache con limite di memoria e controlli di revisione è un esperimento locale.
- Verificati con adapter i percorsi legacy e orchestratore per risposta errata registrata e cache con e senza quota. Con il flag spento il caso 135 EUR anziché 35 EUR resta accettato. Con il flag attivo viene bloccato. L'assegnazione operatore effettiva non è dimostrata da questo test.
- Il taglio adattivo usa il tokenizer locale verificato e finestre per le righe lunghe senza scartare la coda. La ricostruzione OCR ripristina alcuni separatori tipografici senza indovinare cifre.
- La proiezione strutturata e le decisioni di instradamento sono esercitate nel banco di prova. Il collegamento completo ai repository e agli effetti applicativi resta da convalidare. La simulazione non genera risposte né assegna a priori l'esito di una prenotazione.

## Evidenze diagnostiche

Due campioni già osservati. Nessun nuovo cieco consumato. Entrambi i rami usano le stesse regole decisionali v2. Il controllo rappresenta una proiezione ridotta delle fonti, senza riprodurre l'intero worker v1. Le differenze non stimano l'effetto sul traffico reale.

| Campione | Controllo | Candidato |
|---|---:|---:|
| Sviluppo, prove complete | 177/200 | 197/200 |
| Diagnostico, prove complete | 175/400 | 364/400 |
| Solo documenti diagnostici | 175/225 | 189/225 |
| Strutturati | 0/150 | 150/150 |
| Misti | 0/25 | 25/25 |

Il candidato copre 214/250 richieste che richiedono documenti e 264/300 critiche. Copertura per prezzi 88/100, orari 76/100 e prenotazioni/disponibilità 100/100. Queste ultime misurano la presenza delle prove previste, senza esecuzione di operazioni. I 36 casi residui sono scansioni, 12 prezzi e 24 orari. Un mancato riscontro testuale può anche indicare una separazione delle parole diversa. Non classificare automaticamente questi errori come prezzi sbagliati.

Usare i file *.comparison.json e *.comparison.jsonl in eval/ai_reliability/v2/results. Il confronto combina proiezione e retrieval registrato ONNX/RapidOCR. L'aggiustamento spazi è riprodotto dopo la selezione sui risultati OCR registrati, senza ricodificare gli indici. I file *.summary.json e *.matrix.csv misurano separatamente la sola proiezione delle pagine testuali, escludendo le scansioni. In quel controllo la copertura candidata è 350/400. L'esperimento tiene separati il contributo della proiezione e quello del recupero.

Instradamento diagnostico 99/100 coerente con la categoria attesa. Il caso scn-hq-est-en-20 viene bloccato perché il tenant è sospeso, mentre l'etichetta richiede un rifiuto esplicito. Non indebolire la sospensione. Due richieste risolvibili contenenti «urgente» sono ancora indirizzate allo staff. Nessun dato su risoluzione autonoma autentica, allucinazioni del generatore o messaggi realmente consegnati.

## PostgreSQL locale

PostgreSQL 17.11, pgvector 0.8.7, Docker effimero con 2 CPU e 1 GiB. Cento codici sintetici, tre ripetizioni, vettori MiniLM reali con duplicati deliberati tra tenant. Piani e risultati in eval/ai_reliability/artifacts/pg_bis.json. Per il tenant piccolo la presenza del codice nei primi tre è 20% per coseno esatto, 15% forzando HNSW e 100% per FTS con il codice già estratto. Sul tenant grande FTS raggiunge 100% e p95 21,06 ms, la fusione con trigrammi raggiunge 100% e p95 274,43 ms. I tempi includono il round trip locale, escludono l'encoding e non sono una previsione VPS. La prova non include il riconoscimento del codice dalla domanda nel ramo FTS. Evitare di applicare la fusione indiscriminatamente. Nessuna rimozione di HNSW.

## Riproduzione

Usare il runtime Python 3.12 verificato, PYTHONPATH nella radice e MELPIS_EMBEDDING_MODEL_DIR sullo snapshot locale e8f8c211226b894fcb81acc59f3b34ba3efd5f42. Conservare una copia dei risultati prima di rigenerarli.

1. python -m eval.ai_reliability.v2.harness
2. python -m eval.ai_reliability.v2.matrix
3. python -m eval.ai_reliability.v2.retrieve per rigenerare anche il retrieval. Saltare questo comando per riprodurre il confronto sulle tracce archiviate.
4. python -m eval.ai_reliability.v2.compare
5. python -m scripts.run_ai_reliability_pg_bench solo con il Docker locale isolato e immagine già presente. Non passare DSN.

## Decisione successiva

Bloccare l'uso automatico di tariffe o orari scansionati incerti. Per le prime attività far verificare allo staff soltanto le righe critiche che non trovano riscontro in una fonte strutturata approvata. Verificare poi revoca e aggiornamento di quelle righe e il percorso completo sui worker. Restano da provare persistenza, concorrenza, assegnazione e uscite generative. Conservare le soglie originali. Nessun nuovo cieco, OpenRouter, cambio quote o Fase B finché mancano le prove.

## Verifiche eseguite

- Prima sessione completa riuscita nel container dedicato con schema e migrazioni locali, 134 test superati. Il ruolo postgres necessario alle fixture è stato creato esclusivamente nell'istanza temporanea. La verifica iniziale senza questo ruolo aveva fallito in fase di preparazione.
- Dopo gli ultimi ritocchi di instradamento e cache, 125 test superati nella suite locale senza DB. Non sommare i due numeri. Docker non era più disponibile alla verifica finale, perciò la suite DB non è stata rieseguita dopo gli ultimi ritocchi.
- git diff --check senza errori. Hash locali in eval/ai_reliability/v2/file_sha256.json. Questo manifest documenta le versioni osservate dopo il confronto e non costituisce un sigillo preventivo.
