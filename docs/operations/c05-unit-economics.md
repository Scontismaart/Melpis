# C05 · Economia unitaria e coorti Melpis V1

Stime preparatorie del 3 dicembre 2026 per la [#100](https://github.com/Scontismaart/Melpis/issues/100). Mercato iniziale Italia, vendite B2B e B2C. I prezzi approvati di €29, €69 e €149 sono imponibili prima dell'eventuale IVA. Le quote restano 500, 2.000 e 10.000 risposte. Importi stimati, nessuna misura di consumo o scelta di regime fiscale. [Contratto commerciale #95](https://github.com/Scontismaart/Melpis/issues/95), [prove Stripe Test #99](https://github.com/Scontismaart/Melpis/issues/99).

## Fonti e ipotesi riproducibili

- **AI.** Tariffe per milione di token del 20B `$0,07/$0,15` e del 120B `$0,15/$0,60` in input/output sull'esatto endpoint Bedrock Irlanda. OpenRouter Business applica l'8% al momento dell'acquisto del credito, senza quota mensile o licenza fissa pubblicata. Le condizioni pubbliche indicano un minimo di $5 per acquisto di crediti, pari a $5,40 con la fee se l'8% è l'unico onere. L'acquisto prepagato è un'uscita di cassa, mentre il costo sotto alloca il credito consumato e la fee. Non si aggiunge di nuovo il costo del credito. Verificare pricing, eventuali imposte, costi valuta e condizioni effettive prima di un GO. [Catalogo UE 20B](https://eu.openrouter.ai/api/v1/models/openai/gpt-oss-20b/endpoints), [catalogo UE 120B](https://eu.openrouter.ai/api/v1/models/openai/gpt-oss-120b/endpoints), [prezzi OpenRouter](https://openrouter.ai/pricing), [termini §4.1](https://openrouter.ai/terms/).
- **Cambio.** 1 EUR = 1,0856 USD il 2 dicembre 2026, solo riferimento per il calcolo. Ai tassi reali possono aggiungersi commissioni di conversione. [Serie BCE USD/EUR](https://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A?startPeriod=2026-12-02&endPeriod=2026-12-02&format=csvdata).
- **Stripe.** Un pagamento mensile andato a buon fine per cliente. Carta standard SEE 1,5% + €0,25 e Billing a consumo 0,7% del volume incassato. Applichiamo le percentuali al totale incassato, IVA inclusa se dovuta. Carte premium, conversione, contestazioni, rimborsi, imposte sulle commissioni e tariffe eventualmente negoziate restano voci separate. Nessun costo Stripe Tax assunto. Nessun rinnovo pagato o Stripe fee è imputato al trial gratuito. [Stripe Payments Italia](https://stripe.com/it/pricing), [Stripe Billing Italia](https://stripe.com/en-it/billing/pricing).
- **Costi accessori.** Sensibilità di €40/mese fissi per coorte per hosting, database, cache, persistenza, backup e monitoraggio e di €1/mese variabile per account attivo, trial compresi, per traffico, email e capacità marginale. Sono parametri di simulazione senza preventivo. Il costo CPU/RAM degli embedding locali e l'indicizzazione sono compresi nella sensibilità infrastrutturale, senza tariffa a token esterna. Il sostegno delle quote PDF/RAG e la crescita per scaglioni hanno gate distinti. Meta resta separato come previsto dal contratto commerciale. Supporto umano, servizi fiscali, costi societari, imposte sul reddito, spese straordinarie e IVA sugli acquisti non sono incorporati nei risultati. [Embedding locale e servizio privato](../../src/core/documenti/isolated.py), [benchmark da completare #97](https://github.com/Scontismaart/Melpis/issues/97).

| Scenario | Uso della quota nel mese | Input per esecuzione | Output visibile | Ragionamento incluso nell'output fatturato | Esecuzioni fatturabili equivalenti per risposta |
|---|---:|---:|---:|---:|---:|
| Ordinario | 35% | 2.500 | 220 | 130 | 1,08 |
| Elevato | 75% | 7.000 | 350 | 550 | 1,25 |
| Massimo modellato | 100% | 14.000 | 500 | 1.500 | 1,50 |

Le ipotesi includono token di sistema, conversazione e RAG, dati di tool locali, serializzazioni JSON, ragionamento e chiamate successive. Il moltiplicatore rappresenta il costo atteso delle esecuzioni aggiuntive, incluse risposte fatturabili scartate, e approssima retry e tool multi-step. OpenRouter indica che gli errori riconosciuti normalmente non fatturano token del modello. Un esito di rete incerto resta costo riservato finché riconciliato. Nessuna cache scontata o plugin esterno a pagamento. L'output è sempre la somma di visibile e ragionamento in questa simulazione. Il massimo modellato di 2.000 token di output per esecuzione è uno scenario prudenziale sopra il tetto di invio attuale di 1.000 di `crea_llm`. Prima dell'attivazione accertare che il provider applichi il limite effettivo a visibile e ragionamento e verificare come quest'ultimo venga incluso nei contatori autorevoli per evitare duplicazioni. [Tetto applicativo](../../src/core/llm_config.py), [prezzi e gestione tentativi](https://openrouter.ai/pricing), [token di ragionamento](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens).

Formula per risposta in EUR prima delle imposte sul fornitore

```text
base_usd = (input * tariffa_input + (output_visibile + ragionamento) * tariffa_output) / 1000000
costo_eur = base_usd * esecuzioni_fatturabili_equivalenti * 1.08 / 1.0856
ai_mese = costo_eur * quota * percentuale_della_quota
costo_trial = costo_eur * 150 * percentuale_della_quota
stripe = (prezzo_base * (1 + aliquota_iva) * 0.022) + 0.25
contributo_unitario = prezzo_base - stripe - ai_mese - costo_variabile_per_account
```

Tenere precisione completa durante i calcoli e arrotondare ai centesimi per le tabelle. Per confrontare i modelli si usano gli stessi token iniziali. Il benchmark potrà trovare consumi, retry e qualità diversi. Le risposte di prova si fermano al primo limite fra 7 giorni e 150. Se il cap commerciale effettivo è raggiunto prima, va riesaminata la capacità prima di offrire il servizio.

## Costo per risposta, trial e abbonamento

| Modello | EUR per risposta ordinario / elevato / massimo | AI per trial al consumo di scenario | AI per trial pieno di 150 risposte nelle tre ipotesi |
|---|---:|---:|---:|
| 20B | 0,000244 / 0,000777 / 0,001910 | €0,01 / €0,09 / €0,29 | €0,04 / €0,12 / €0,29 |
| 120B | 0,000629 / 0,001977 / 0,004924 | €0,03 / €0,22 / €0,74 | €0,09 / €0,30 / €0,74 |

Al costo AI del trial si aggiunge la sensibilità accessoria di €1 per account, così un trial pieno nello scenario massimo pesa €1,29 con 20B e €1,74 con 120B, prima dei fissi condivisi.

| Piano | Base EUR, quota | IVA 22% indicativa | Incassato indicativo | Stripe indicativo |
|---|---:|---:|---:|---:|
| Essenziale | €29, 500 | €6,38 | €35,38 | €1,03 |
| Crescita | €69, 2.000 | €15,18 | €84,18 | €2,10 |
| Scala | €149, 10.000 | €32,78 | €181,78 | €4,25 |

L'IVA del 22% è lo scenario di aliquota ordinaria indicato nel mandato, non stabilisce liquidazione, regime o trattamento per singolo cliente. Con IVA non addebitata, nel solo scenario finanziario corrispondente le commissioni standard ipotizzate scenderebbero a €0,89 / €1,77 / €3,53 sui tre prezzi base. I ricavi netti IVA restano €29 / €69 / €149 nel caso base. Verificare l'inquadramento prima della commercializzazione. [Direttiva IVA e aliquote nazionali UE](https://taxation-customs.ec.europa.eu/taxation/vat/vat-directive/vat-rates_en).

| Modello e piano | AI mensile 35% / 75% / 100% | AI a quota piena ordinario / elevato / massimo | Contributo unitario 35% / 75% / 100% prima dei fissi |
|---|---:|---:|---:|
| 20B Essenziale | €0,04 / €0,29 / €0,96 | €0,12 / €0,39 / €0,96 | €26,93 / €26,68 / €26,02 |
| 20B Crescita | €0,17 / €1,17 / €3,82 | €0,49 / €1,55 / €3,82 | €66,73 / €65,73 / €63,08 |
| 20B Scala | €0,86 / €5,83 / €19,10 | €2,44 / €7,77 / €19,10 | €142,90 / €137,92 / €124,65 |
| 120B Essenziale | €0,11 / €0,74 / €2,46 | €0,31 / €0,99 / €2,46 | €26,86 / €26,23 / €24,51 |
| 120B Crescita | €0,44 / €2,97 / €9,85 | €1,26 / €3,95 / €9,85 | €65,46 / €62,93 / €56,05 |
| 120B Scala | €2,20 / €14,83 / €49,24 | €6,29 / €19,77 / €49,24 | €141,55 / €128,92 / €94,51 |

Il premio per il 120B rispetto al 20B nello scenario elevato ammonta a €0,45 / €1,80 / €9,00 per cliente al mese. Sale rispettivamente a €1,51 / €6,03 / €30,14 nello scenario massimo. In quest'ultimo l'AI 120B vale l'8,5%, il 14,3% e il 33,1% del ricavo netto IVA. La qualità aggiuntiva va dimostrata sul flusso reale, in particolare sulle prenotazioni e nelle cinque lingue. Nei piani più usati il divario economico merita monitoraggio della spesa dopo la scelta.

## Sensibilità per coorte

Composizione Essenziale/Crescita/Scala vicina a 60/30/10, con rappresentanza di tutti i piani e allocazione intera esplicita. Trial aggiuntivi `ceil(clienti / 4)` a ricavo zero, senza ipotesi di conversione. Il fisso di €40 è uguale nelle cinque taglie: è una sensibilità che isola l'effetto scala, da sostituire con i costi per scaglione quando saranno noti. Il variabile vale €1 per cliente pagante o trial. Tutte le cifre seguenti sono EUR mensili e arrotondate dopo l'aggregazione.

| Clienti | Mix E/C/S | Trial | Ricavi prima IVA | IVA raccolta al 22% | Stripe | Fisso / variabile |
|---:|---:|---:|---:|---:|---:|---:|
| 5 | 3 / 1 / 1 | 2 | 305,00 | 67,10 | 9,44 | 40,00 / 7,00 |
| 10 | 6 / 3 / 1 | 3 | 530,00 | 116,60 | 16,73 | 40,00 / 13,00 |
| 25 | 15 / 7 / 3 | 7 | 1.365,00 | 300,30 | 42,89 | 40,00 / 32,00 |
| 50 | 30 / 15 / 5 | 13 | 2.650,00 | 583,00 | 83,63 | 40,00 / 63,00 |
| 100 | 60 / 30 / 10 | 25 | 5.300,00 | 1.166,00 | 167,25 | 40,00 / 125,00 |

| Clienti | AI 20B ordinario / elevato / massimo | Contributo 20B ordinario / elevato / massimo | AI 120B ordinario / elevato / massimo | Contributo 120B ordinario / elevato / massimo |
|---:|---:|---:|---:|---:|
| 5 | 1,18 / 8,04 / 26,36 | 247,38 / 240,52 / 222,20 | 3,04 / 20,46 / 67,96 | 245,53 / 228,10 / 180,61 |
| 10 | 1,66 / 11,34 / 37,15 | 458,61 / 448,94 / 423,12 | 4,28 / 28,84 / 95,78 | 456,00 / 431,43 / 364,49 |
| 25 | 4,50 / 30,63 / 100,38 | 1.245,62 / 1.219,48 / 1.149,74 | 11,56 / 77,93 / 258,78 | 1.238,55 / 1.172,19 / 991,33 |
| 50 | 8,29 / 56,51 / 185,18 | 2.455,08 / 2.406,86 / 2.278,19 | 21,33 / 143,77 / 477,43 | 2.442,05 / 2.319,60 / 1.985,95 |
| 100 | 16,58 / 112,94 / 370,08 | 4.951,17 / 4.854,81 / 4.597,67 | 42,62 / 287,32 / 954,12 | 4.925,13 / 4.680,43 / 4.013,63 |

Per riprodurre le colonne, moltiplicare `costo_eur` per l'uso ipotizzato e per `500 × E + 2.000 × C + 10.000 × S + 150 × trial`. Il contributo sottrae Stripe, AI, fissi e variabili dai ricavi prima IVA. Dividendo il contributo per i paganti si ottiene il residuo medio per cliente dopo i costi modellati. Per il 120B massimo equivale a €36,12 / €36,45 / €39,65 / €39,72 / €40,14 per le cinque taglie. Un preventivo infrastrutturale più alto riduce il contributo euro per euro. Il residuo precede spese aziendali ulteriori e imposte sul reddito.

## Proposta per budget e protezione della capacità

Per il 120B su tutti i piani, proporre envelope mensili per tenant di **€3 / €12 / €60**, equivalenti costo provider più fee nello scenario base, e **€1 per trial** per al massimo 150 risposte. Le stime per il carico elevato a piena quota sono €0,99 / €3,95 / €19,77, e i massimi modellati a piena quota €2,46 / €9,85 / €49,24. Il margine di riserva non dimostra che ogni utilizzo ammesso rientrerà in tali importi. Il budget globale deriva da `3 × E + 12 × C + 60 × S + 1 × trial_ammissioni` più una riserva interna separata e approvata. A cinque clienti e due trial del mix simulato, la proposta iniziale prima della riserva interna è €83 come inviluppo massimo, non come previsione né acquisto. Tenere separati budget test/commerciale e assegnare alle ammissioni capacità già finanziata, anche quando si aprono nuovi trial nello stesso periodo.

Prima dell'adozione misurare inviluppi di costo dentro i flussi supportati, incluse risposte con RAG, reasoning, retry e picchi. Verificare con prova a piena quota che sia possibile offrire tutte le risposte acquistate. Il cap di spesa richiede riserve atomiche preventive lato server in unità coerenti con il ledger, alert anticipati, arresto fail-closed in caso di incertezza e verifica in concorrenza. Un secondo cap del workspace/chiave protegge lo stanziamento provider, con ricarica automatica disattivata e riserva sufficiente per richieste in volo. Anche il benchmark proposto usa uno stanziamento e credenziali dedicati con GO separato. Bloccare la vendita o nuove ammissioni se il collaudo mostra che il cap ostacolerebbe l'utilizzo ordinario della quota. La soluzione è aumentare il budget previa approvazione, ottimizzare token/retry senza regressioni o confermare il 20B se soddisfa tutte le soglie. Quote e prezzi restano quelli deliberati. [Protocollo e prerequisiti software](c05-ai-model-comparison.md), [controlli di spesa OpenRouter](https://openrouter.ai/docs/guides/features/guardrails#budget-enforcement), [#101](https://github.com/Scontismaart/Melpis/issues/101).
