# Melpis · Chiusura tecnica OCR e integrazione V2 · Fase A

**Esito commerciale bloccato.** Le modifiche sono locali nel worktree codex/ai-reliability-phase-a, base a8f589f1. I percorsi sperimentali sono spenti di default. Nessuna autorizzazione alla pubblicazione.

## Verifica indipendente

Il revisore ha preparato otto tabelle prima di vedere l'implementazione e ha congelato il manifest. Ha generato 16 PDF nativi, variando l'ordine di scrittura delle celle, e 8 scansioni. Il confronto normalizza spazi, maiuscole e accenti. Una riga esatta deve conservare anche le condizioni. Il programma di verifica ha restituito codice 1, quindi la prova OCR è fallita.

| Misura | Nativi | Scansioni |
|---|---:|---:|
| Righe complete | 48/48 | 21/24 |
| Numeri associati al nome | 48/48 | 22/24 |
| Condizioni associate | 48/48 | 21/24 |
| Intestazioni | 16/16 | 7/8 |

Due nomi francesi spezzati, una condizione spagnola e un'intestazione italiana letta male. Il manifest, il runner e le registrazioni sono in eval/ai_reliability/independent. La prova verifica l'estrazione, non l'invio di risposte. Il codice di estrazione era congelato prima della prova. Le successive correzioni sui worker e sulla query sono documentate separatamente nel manifest finale.

Sul precedente campione diagnostico da 50 richieste OCR, 21/50 conservano tutte le ancore testuali richieste, contro 14/50 nel precedente confronto. Sono 15/25 prezzi e 6/25 orari. Le cifre della prima ancora sono rintracciabili sulla stessa riga della pagina prevista in 50 casi, un controllo più debole che non certifica associazioni e condizioni. Le 29 mancate corrispondenze restano errori secondo lo scorer. Non sono state sostituite da trascrizioni ideali. Nessun nuovo punteggio globale di autonomia o certificazione generativa.

## Comportamento applicativo

- Lettura delle coordinate PDF, riconoscimento degli spazi da geometria e allineamento del riconoscitore locale, mantenimento di pagina e provenienza. Le tabelle con intestazioni supportate legano le colonne a codice, servizio, prezzo, valuta e condizioni. Le tabelle ambigue non autorizzano da sole un prezzo.
- I metadati OCR provengono dal processo di estrazione. Il recupero V2 blocca il contesto se fra le prove selezionate compare una scansione da verificare. Nei documenti storici con OCR senza dettaglio per pagina si considera incerto tutto il documento. Questa scelta può causare escalation in più.
- Per usare una scansione come fonte operativa, il titolare o manager deve controllare le righe critiche sull'originale e sostituire la fonte con un documento testuale verificato attraverso la reindicizzazione esistente. Non esiste un'approvazione automatica della trascrizione. Le eccezioni agli orari vanno mantenute anche nel profilo autorevole.
- I due worker usano il profilo corrente dell'organizzazione e fonti pubblicate, saltano cache semantica e risposta rapida in modalità V2, controllano versione e accesso prima e dopo la generazione e prima della consegna. Per i codici supportati la ricerca vincola il codice intero nella query tenant prima del limite e rifiuta insiemi ambigui troppo grandi. Nessuna sostituzione con un codice simile.
- Il percorso V2 controlla l'associazione fra servizio richiesto, servizio menzionato e tariffa. Sono stati corretti i replay con cambio di versione e le false conferme plurali. Un passaggio allo staff richiede una presa in carico osservabile. Una revoca successiva all'accettazione del provider non può ritirare il messaggio.
- Le decisioni che non autorizzano la generazione nei worker possono confluire nel passaggio allo staff anche quando il banco diagnostico classifica il caso come chiarimento. Il catalogo con runtime_enabled falso resta escluso, così come le disponibilità senza revisione. La prenotazione canonica conserva i propri controlli. La validazione della prosa libera resta euristica.

## Perimetro e riproduzione

Usare Python locale verificato con PYTHONPATH nella radice e asset ONNX già presenti. I flag sperimentali per le prove locali sono MELPIS_AI_REL_RUNTIME_V2, MELPIS_AI_REL_GUARDRAILS_V2, MELPIS_AI_REL_OCR_LAYOUT e MELPIS_AI_REL_ADAPTIVE_CHUNKING. Il runtime richiede anche il guardrail. Nessuna impostazione permanente modificata.

- python -m eval.ai_reliability.independent.run ripete il controllo sul manifest ormai osservato.
- python -m eval.ai_reliability.v2.scan_probe riesegue solo le 50 richieste diagnostiche con RapidOCR e ONNX. Conservare la registrazione precedente prima della ripetizione.
- python scripts/check_tenant_scoping.py verifica staticamente le query. git diff --check verifica la patch tracciata.
- Una scansione è passata anche attraverso il vero processo isolato con limite di memoria e ambiente filtrato. Ha restituito una pagina correttamente marcata per la revisione.
- La suite applicativa usa adapter per provider, stato e invio. Docker era spento. Nessuna prova del nuovo SQL contro PostgreSQL né di concorrenza persistente in questo ciclo. Il benchmark PostgreSQL precedente non copre queste modifiche.
- I risultati non autorizzano inferenze OpenRouter, uso di credenziali reali o Fase B. Il prossimo controllo utile è una prova locale su PostgreSQL isolato di aggiornamento della fonte durante un invio e di replay concorrente. Per l'OCR rimane obbligatorio mantenere il blocco operativo finché un nuovo campione indipendente non supera i criteri.

Artefatti di controllo in eval/ai_reliability/v2/ocr_frozen.json, eval/ai_reliability/v2/results/scan_probe.jsonl e eval/ai_reliability/v2/final_ocr_runtime_sha256.json.

## Esito della regressione finale

223 test superati in 24,48 secondi. Controllo statico del perimetro tenant superato. Patch tracciata senza problemi di spaziatura. La suite indipendente OCR è separata dai 223 test e resta fallita.
