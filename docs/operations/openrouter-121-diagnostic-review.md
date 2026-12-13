# OpenRouter e Melpis V1 Â· Decisione tecnica per la #121

13 dicembre 2026 Â· Analisi offline su bcae42cdb12650d11226bdd673447f8f5bb248ca Â· Nessun permesso operativo aggiuntivo

## Esito e limite probatorio

La generazione Ã¨ riuscita. L'ultima lettura autenticata ha raggiunto il verificatore. Le corrispondenze confermate riguardano ID, tentativo, workspace, modello, provider, unico upstream con stato 200, pin irlandese e costo totale GET compatibile con i token nativi e la tariffa bloccata. La traccia contiene i flag BYOK negativi. Il tier e cinque contatori accessori sono nulli. Il percorso `text-cost-v1` ammette questa combinazione. Il costo osservato in Chat Ã¨ 0,0007244 USD, la riserva Ã¨ 0,00250 USD. Il vecchio rapporto non contiene il costo GET, i token o il risultato del confronto tra importo GET e Chat.

Nel codice integrato il flag `tariff_matches` viene scritto prima dei controlli su request ID, data, contatori e dettagli di prezzo. `receipt_verified` viene scritto dopo il ritorno del verificatore, prima di chiamare il finalizzatore. L'assenza del secondo flag colloca il problema tra quei punti, incluso un eventuale errore interno. La transazione finale non Ã¨ stata raggiunta. La scadenza del lease, il commit e l'audit non spiegano quel 503. Lo stato successivo Ã¨ uncertain/unresolved con hold, versione 4, quota invariata e zero audit di riconciliazione. Il claim Ã¨ consumato.

SHA-256 del rapporto autentico locale verificato in sola lettura
`ef6d1614d9b97ebc2d47a2c31a6e7caaad823441b25f34c4a2a38502192887ee`.

### Esperimento di non identificabilitÃ 

Ho usato una ricevuta sintetica di testo con identitÃ  fittizie, 10 token in ingresso, 4 in uscita, un token di ragionamento giÃ  compreso e costo 0,00000460 USD. Non sono i conteggi della generazione autentica. Ho cambiato un solo elemento alla volta. Ognuna delle tredici varianti provoca un rifiuto e produce sulla versione integrata lo stesso insieme di indicatori del vecchio rapporto, confrontato chiave per chiave al netto dello stato HTTP giÃ  noto.

| Variazione sintetica | Codice ora disponibile |
|---|---|
| Importo upstream positivo | `upstream_inference_cost_nonzero` |
| Importo fisso per richiesta | `upstream_inference_request_cost_nonzero` |
| Durata fatturata | `billed_duration_ms_nonzero` |
| Sconto cache | `cache_discount_nonzero` |
| Usage divergente | `usage_mismatch` |
| Ripartizione costo input incoerente | `upstream_inference_prompt_cost_mismatch` |
| Latenza non disponibile | `latency_invalid` |
| Request ID di formato non ammesso | `request_id_invalid` |
| Ragionamento superiore alla completion | `reasoning_range` |
| Esito finale anomalo | `finish_reason_unsuccessful` |
| Data illeggibile | `created_at_invalid` |
| Token letti dalla cache | `native_tokens_cached_nonzero` |
| Preset inatteso | `preset_present` |

La lista dimostra che non si puÃ² risalire al singolo campo dal primo rapporto. Non stima la probabilitÃ  di ciascuna causa. Un confronto su altre combinazioni di forme e valori, 864 casi sintetici sul profilo testuale, non ha rilevato cambiamenti nell'esito tra accettazione, blocco e conflitto di spesa.

## Contratto del provider

L'[esempio ufficiale di Generation](https://openrouter.ai/docs/api/api-reference/generations/get-generation) combina `is_byok=false`, un totale di 0,0015 USD e `upstream_inference_cost=0,0012`. Nell'esempio figurano anche un altro provider e modello, instradamento globale, streaming, tier priority e servizi aggiuntivi. Non rappresenta il profilo Melpis.

Lo [schema OpenAPI](https://openrouter.ai/openapi.json), sezione GenerationResponse.data, descrive invece `upstream_inference_cost` come costo sulla chiave propria del provider, nullo o zero fuori BYOK. Nessuna delle due fonti dimostra il valore nella nostra GET. Lo schema distingue inoltre le seguenti voci.

| Campo | Significato e trattamento proposto |
|---|---|
| `total_cost` | Totale USD della generazione, fonte per il ledger dopo la verifica di identitÃ . |
| `usage.cost` della Chat | Riscontro giÃ  legato al worker originale per questa prova. Il frontend non puÃ² fornirlo. |
| `usage` di Generation | Importo USD. Una divergenza segnalata va indagata. Non sommarlo al totale. |
| `upstream_inference_cost` | Segnale ambiguo. Non aggiungerlo al costo nÃ© interpretarlo isolatamente come flag BYOK. Per il Test proporrei di degradarlo ad avviso solo con l'insieme di prove sotto indicato. |
| `upstream_inference_request_cost` | Tariffa fissa per richiesta. Un importo positivo contraddice il contratto originario senza fee. Mantenere il blocco. |
| `billed_duration_ms` | Tempo fatturato, diverso dalla latenza. Positivo indica una dimensione economica diversa dal solo testo a token. Mantenere il blocco. |
| Costi parziali prompt/completion | Sono valori di dettaglio dopo sconti. Non costituiscono la scomposizione del campo upstream complessivo. Se il totale Ã¨ triplicemente confermato, proporrei di rendere diagnostico un disallineamento dei soli dettagli validi. |
| `latency` | Telemetria nullable. Se assente registrare indisponibilitÃ  e conservare la misura locale separata, se esiste. Non usare il tempo della GET come latenza di generazione. Verificare il contratto dei consumatori prima di ammettere null nel ledger. |
| Tier, reasoning e cache | Ignoto resta ignoto. I token di ragionamento non si sommano due volte. Il Test vincola nativi, reasoning, assenza di cache e costi extra. |

[Riferimento per l'accounting](https://openrouter.ai/blog/llm-cost-per-customer/), [routing](https://openrouter.ai/docs/guides/routing/provider-selection), [ZDR](https://openrouter.ai/docs/guides/features/zdr). La disponibilitÃ  dei metadati non autorizza la conservazione dei contenuti. La regione edge non prova l'ubicazione dell'upstream.

## Decisione raccomandata

Separare tre responsabilitÃ  usando il percorso esistente.

1. **Attribuzione e sicurezza.** Conservare controlli su owner AAL2, tenant, worker, lease, chiave originale, workspace, rotta autorizzata, ID ed external_user, finestra temporale del dispatch, EU, ZDR, endpoint, modello, no fallback, nessun errore e due flag BYOK esplicitamente falsi. Un ID precedentemente osservato e discordante blocca la riconciliazione. Il solo ID non autorizza pagamenti o sblocchi.
2. **Spesa.** Per questa prova conservare la corrispondenza esatta Chat = totale GET = prezzi originali per token nativi, positiva ed entro la riserva. Nessuna imputazione presunta di valori mancanti. Un costo fisso, fatturazione a tempo, cache, strumenti, extra, evidenze di diversa credenziale, o importi contraddittori restano bloccanti. Non far dipendere la decisione dal file diagnostico.
3. **Effetti.** Validare ancora l'autorizzazione e le prove persistite prima della scrittura. Conservare il confronto atomico dello stato, audit ed evidenze nella transazione, ricalcolo del blocco, quota invariata e assenza di replay dell'output. Verificare tramite rilettura e una ripetizione locale senza ulteriori GET. Se l'uscita dalla transazione fallisce, lo stato Ã¨ incerto fino alla lettura del ledger.

**Decisione approvata per text-cost-v2, esclusivamente sul recovery sintetico 4→5.** La [verifica storica del pannello Test nella #121](https://github.com/Scontismaart/Melpis/issues/121) documenta che Amazon Bedrock BYOK non era configurato. La prova del 13 dicembre conferma il doppio flag negativo. Il launcher dedicato verifica le impronte dei tre rapporti, la generazione, il worker precedente e la chiave originale. Il permesso deve essere emesso solo in quel contesto. Un importo upstream non negativo e le due ripartizioni valide ma discordanti sono annotati in receipt_notes. Non si aggiungono al totale. Entrambi i flag BYOK della nuova ricevuta devono essere esplicitamente falsi. Restano vincolanti la tariffa congelata, il costo osservato in Chat, il totale GET, la riserva e i controlli sui servizi accessori. Importi malformati, fee, durata fatturata e sconti cache diversi da zero rimangono bloccanti. Rischio residuo accettato per i soli dati sintetici di informazioni interne del provider non coerenti. I criteri originali rimangono invariati per gli altri percorsi.

La latenza assente o nulla resta null in ledger e audit con la nota latency_unreported. Un valore esplicito malformato resta bloccante. La riconciliazione scrive direttamente la prova Generation API. Il percorso separato per la risposta tardiva del worker mantiene la validazione della propria latenza. Nessuna variazione al profilo commerciale o alla #101.

Per la V1 commerciale usare il totale autentico quale costo del provider, separato da stima e quota. Le normali risposte complete dovrebbero essere contabilizzate dalla risposta stessa. La GET serve per l'incertezza. Non introdurre una doppia chiamata per ogni messaggio, un secondo ledger o un provider alternativo per recuperare una generazione esistente. Limitare la formula esatta ai contratti a tariffa fissa e completamente noti. Niente tolleranza percentuale generica. Documentare precisione, arrotondamento, sconti e massimali per ciascun profilo commerciale nella #101.

## Diagnostica e conservazione

La route mantiene il messaggio pubblico generico. Il processo Test raccoglie internamente la fase, il primo motivo, le altre anomalie indipendenti, gli stati dei campi ammessi, le corrispondenze e l'esito della transazione. Una struttura indecifrabile blocca i controlli dipendenti. La posizione di un errore interno usa solo modulo ammesso e numero di riga da leggere sul medesimo commit. Nessun traceback, valore libero, chiave, richiesta, risposta integrale o identificatore nel checkpoint diagnostico.

Il runner di laboratorio crea in esclusiva `recovery-diagnostic.json` prima dell'operazione locale ASGI e sincronizza il risultato in un blocco finally prima della rilettura del database. Un'interruzione gestita conserva la traccia. Un guasto hardware, arresto forzato o disco pieno puÃ² lasciare un file vuoto o incompleto. Un checkpoint illeggibile non significa che la GET non sia avvenuta. Non ripetere automaticamente. Non usare il checkpoint per autorizzare il ledger. Trattarlo come evidenza operativa riservata, fuori dal repository e soggetta alla policy di conservazione applicabile. I dati classificati consentono di ricreare la classe del difetto con fixture sintetiche, non di ricostruire gli importi originali.

## Passaggio operativo

Il permesso attuale Ã¨ esaurito. Il candidato locale contiene il meccanismo per il successivo permesso server separato, e non modifica il database storico. Non rilanciare il vecchio helper. Il processo server deve ricevere, una sola volta dopo GO, il worker preciso del claim 4 come recovery_parent oltre al bersaglio originale. Nessun campo HTTP puÃ² attivarlo. La transazione richiede la storia dei tre claim, lo stato incerto in hold e il lease scaduto. Il passaggio atomico 4â†’5 impedisce una seconda GET anche se la prima non riesce. Non usare il valore corrente del worker per rigenerare automaticamente un consenso. Il launcher locale successivo dovrÃ  vincolare il nuovo report storico tramite impronta, usare recover_with_checkpoint e verificare la versione e l'albero integrati prima dell'input segreto. Nessun comando generativo. L'integrazione deve comprendere in un'unica PR il criterio concordato e le prove offline. Dopo review, CI e merge autorizzato, una sola GET UE senza retry, entro 12 secondi, stessa chiave protetta. Se il dato non Ã¨ piÃ¹ disponibile, nessuna generazione sostitutiva automatica. Se una prova essenziale manca o Ã¨ discordante, conservare il blocco. B3 e B4, e quindi la chiusura, dipendono da una riconciliazione autentica verificata. I gate della #101 restano invariati.

## Risultati offline precedenti alla decisione text-cost-v2

- Suite mirata su PostgreSQL 16 con pgvector, trasporto simulato, test unitari, contabilitÃ  e runner. 312 superati, 468 avvisi. Due errori di setup per nomi di casi troppo lunghi su Windows sono stati eliminati assegnando nomi brevi. Il caricamento del runner nel test usa il file del checkout per evitare la collisione di nome con un pacchetto scripts.
- Dopo l'aggiunta del ramo facoltativo per il worker della versione 4, tutti i 17 casi di rinnovo superati, inclusi i 14 giÃ  presenti nella suite e tre nuovi casi. Successo con audit unico e ripetizione idempotente, rifiuto della storia incoerente e rifiuto con costo upstream positivo senza ulteriore lookup. I numeri delle due esecuzioni non vanno sommati.
- Interruzione dopo HTTP 200, rifiuto multiplo, errore di audit e stato di commit incerto distinti. Verificati anche isolamento tenant, autorizzazioni, rotazione della chiave, conservazione della quota, blocco e impossibilitÃ  di usare la diagnostica come fonte di autorizzazione.
- Lint di CI e controllo di scope tenant superati. Review tecniche e di sicurezza indipendenti, con correzioni per cancellazione, errore interno del validatore, conflitto e stato di commit incerto. Nessun P0/P1 residuo identificato nella review. Nessuna CI remota o autorizzazione operativa implicita.
