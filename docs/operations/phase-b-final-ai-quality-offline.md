# Melpis V1 · Verifica offline della qualità AI

Base 486003c7, ramo codex/final-ai-quality-reliability, PR #285. Esito commerciale NO-GO.
Nessuna nuova generazione, spesa, migrazione remota o consegna WhatsApp reale.

## Evidenze e limiti

Il 21 dicembre il 120B ha superato 5/35 scenari risolvibili. Il 20B ne ha eseguiti solo sei.
Nel confronto successivo IT/EN entrambi hanno superato 9/16 scenari risolvibili secondo il protocollo congelato.
La revisione comprensiva della lingua dava 10/16 al 120B e 7/16 al 20B. I rinvii evitabili erano
rispettivamente 6/16 e 5/16. I due campioni non sono direttamente confrontabili.

Il replay storico usa solo gli eventi già prodotti. Dei 44 turni, 39 contengono una risposta
prima della validazione con evidenza di scope. Cinque non sono riproducibili a questo livello.
La ricostruzione usa i testi originali, un profilo vuoto e metadati sintetici. Il clock di prova
è fissato al giorno dello scenario. Non ricostruisce azioni strutturate, embedding o trasporto.

| Classe storica | Turni | Risultato del replay |
|---|---:|---|
| Orari bloccati | 8 | 6 accettati, 2 localizzati e verificati di nuovo |
| Formato interpretato come identificativo | 2 | 2 accettati |
| Prezzo richiesto assente | 2 | generazione evitata, verifica dello staff richiesta |
| Altri testi ammessi | 27 | restano ammessi, incluse due offerte prive di intestazione |

La versione di partenza ha riprodotto tutti e dieci i falsi blocchi. Il loro superamento
non misura la qualità finale. Non esiste una risposta autentica recuperabile per il turno
successivo già trasferito allo staff. Una ricevuta riconciliata con contatori anomali
non permette di ricostruire il messaggio. Resta il passaggio prudenziale senza nuovo invio.

## Decisioni e verifiche

- Conservare intestazioni promozionali e colonne nelle finestre della stessa pagina.
  Escludere offerte scadute, future o temporalmente incerte nel fuso dell'attività.
  Le righe storiche già separate dalla scadenza restano indistinguibili dai listini ordinari.
  Ricostruire gli indici interessati dagli originali prima dell'uso commerciale.
  Verificare manualmente intestazioni su più pagine e scansioni incerte.
- Accettare finestre singole IT/EN con giorno pertinente e fonte univoca. Mantenere
  i blocchi su conflitti, orari scambiati e affermazioni aggiuntive non verificate.
  Gli orari articolati e i cambi di giorno richiedono ulteriore copertura.
- Trattare un codice secondario come descrittore solo con identità verificata e nome
  completo. Mantenere la verifica di valuta, variante e unità.
- Leggere gli ultimi messaggi del tenant in ordine cronologico prima del recupero.
  Usare solo il singolo identificativo condiviso nell'ultimo scambio per domande brevi.
  Prezzi e disponibilità continuano a richiedere evidenza corrente.
- Esplicitare la lingua nel prompt e localizzare avvisi iniziali, attese e chiarimenti.
  Il riconoscimento linguistico è euristico. L'audit prospettico score_delivery_v2
  verifica indici, lingua IT/EN e ticket, senza ricalcolare i risultati storici.
  Sinonimi, correttezza semantica e naturalezza richiedono revisione cieca.
- Verificare con PostgreSQL isolato il ticket su tariffa mancante su entrambi i worker,
  lo scope della cronologia e il percorso di generazione simulato. Nessuna autorizzazione
  operativa è stata delegata al modello. Nessuna modifica alle quote o alla contabilità.

## Riproduzione

Dalla radice del worktree, con il percorso locale del registro storico nella variabile
ITEN_LOG e l'immagine PostgreSQL prevista dallo script già disponibile.

~~~powershell
python -m eval.ai_reliability.phase_b.replay_validation $env:ITEN_LOG --clock 2027-01-04T12:00:00+01:00
python -m pytest -q tests/unit/test_dialogue_resolution.py tests/unit/test_it_en_scorer.py tests/unit/test_it_en_runtime_delivery.py tests/unit/test_single_day_hours.py tests/unit/test_promotion_scope.py tests/unit/test_tariff_identity.py tests/unit/test_table_availability.py
python scripts/run_phase_a_closure_pg.py --pg-session-user-postgres --mode pytest --junit quality.xml tests/core/test_phase_b_application_postgres.py tests/core/test_phase_a_closure_postgres.py tests/core/gdpr/test_c24_visibility.py tests/core/guardrails/test_feedback.py
python -m ruff check src/ tests/ scripts/ --select E9,F63,F7,F82
~~~

## Certificazione ancora necessaria

Verificare il profilo Test autorizzato UE/ZDR, costi e riserve, poi effettuare un confronto
appaiato di sviluppo. Congelare modello, commit, rubriche e nuovo campione prima della prova
indipendente. Usare document_chunks per pagina, controllare le date, il servizio prenotazioni,
i tenant esca e le revoche. Verificare separatamente generazione e consegna su tutti i turni.
Contare errori, mancata esecuzione e rinvii inutili nel denominatore previsto. Richiesti almeno
98% di risposte complete, massimo 2% di insuccessi e zero eventi critici osservati.
Nessun riuso delle vecchie prove a fini certificativi.
