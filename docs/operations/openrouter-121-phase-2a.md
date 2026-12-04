# #121 — OpenRouter Free: rotta, costo e recovery

Baseline `e6958fdc35f630bd1a4fe254e0ef0ae8ac4d08c8`. Fase esclusivamente software. B3 e B4 operativi restano aperti e bloccano la beta.

## Controlli nel percorso applicativo

- Prima di ogni dispatch OpenRouter Free, il backend interseca il catalogo filtrato per la stessa credenziale, gli endpoint dello SKU e il registro ZDR. Richiede un'identità canonica esatta, un solo endpoint selezionato dal pin, prezzi espliciti a zero, chat testuale, parametri supportati e assenza di Safety Retention. Informazioni mancanti o incoerenti bloccano prima dell'intento. L'adapter verifica sul payload effettivo il pin singolo, l'esclusione dei fallback, il diniego di raccolta, ZDR, compatibilità dei parametri e limiti zero.
- Il ledger con scope tenant conserva la rotta autorizzata, il contratto di costo e un confronto crittografico della credenziale specifico per tentativo. Il valore non contiene la chiave e varia tra tentativi. L'evidenza append-only del dispatch ne vincola l'impronta. Una nuova configurazione non sostituisce la rotta storica. La GET usa lo stesso gateway globale e la stessa credenziale, e verifica ID, `external_user`, modello, provider, eventuale request ID e timestamp. Il nome provider va interpretato insieme al dispatch vincolato a un solo endpoint. Il futuro collaudo conserva anche la traccia upstream di Activity correlata quando disponibile.
- La verifica accetta soltanto un costo autentico esattamente zero e billing condiviso, con aritmetica decimale. Un costo positivo correlato rimane evidenza privata e mantiene l'hold anche se la ricevuta non prova l'uso o arriva da un worker in ritardo. Token di ragionamento eventualmente presenti contano come sottoinsieme del completamento. Le risposte ambigue e i costi non verificabili non sbloccano. Il formato manuale v1 non documenta rotta o costo esatto e non può finalizzare un tentativo Free OpenRouter. La doppia approvazione resta in vigore dove il formato è applicabile.
- Un owner o manager attivo con AAL2 recente può eseguire il recovery deterministico. Verifica delle autorizzazioni prima e dopo il contatto col provider, fencing, epoch, audit e finalizzazione atomica restano in vigore. Il retry resta limitato ai 404, massimo quattro GET in 12 secondi. Nessun replay dell'output, nuova generazione o accredito commerciale nel recovery.

[Routing](https://openrouter.ai/docs/guides/routing/provider-selection) · [Registro ZDR](https://openrouter.ai/api/v1/endpoints/zdr) · [Generation API](https://openrouter.ai/docs/api/api-reference/generations/get-generation) · [Token di ragionamento](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens)

## Protocollo B3–B4

`tests/core/test_openrouter_121_app_recovery.py` esercita FastAPI, autenticazione, riserva A04, CrewAI, dispatch A03, persistenza ID, guasto controllato, scadenza del lease verificata da PostgreSQL, recovery con AAL2 e ripetizione idempotente. Il guasto è una monkeypatch nel solo test. Il trasporto registrato conta una POST simulata. Il test non offre una modalità live.

Per una prova successiva autorizzata, usare un nuovo tenant sintetico su PostgreSQL isolato e una credenziale Test inserita in modo protetto. Prima di ogni chiamata confermare scope, zero costi, ZDR rigoroso, nessun BYOK o endpoint privato applicabile, log e Temporary Output Storage disabilitati. Sostituire il solo trasporto simulato in un harness locale revisionato, con limite di una sola POST e guardia che blocchi ulteriori invii. Lasciare inalterati payload e ricevuta server. Riutilizzare il punto di guasto del test, dopo la persistenza dell'ID e prima della contabilizzazione, e attendere la durata effettiva del lease. Verificare ricevuta autentica, prova di routing correlata, delta del ledger, audit, sblocco derivato e contatore A04 invariato. Un risultato incerto, 429, mismatch o costo non accertato arresta il collaudo. Nessun tentativo storico va riusato.

## Disponibilità e alternativa

Lettura pubblica conclusiva del 4 dicembre 2026. Su 474 modelli e 1.060 endpoint nel registro ZDR, le sole coppie `:free` a zero con Safety Retention esclusa sono ScaleDown ToolCall su `scaledown/us` (non operativo e dedicato alle tool call) e due Perplexity Decider (modelli di decisione, privi dei parametri chat richiesti). Nessuna rotta testuale idonea verificata. I cataloghi pubblici non certificano la disponibilità per la chiave Test.

Se il blocco Free persiste, sottoporre a GO separato una prova minima di GPT-OSS-120B su `amazon-bedrock/eu-west-1` via gateway UE. Servono lo stesso gateway e la stessa chiave per catalogo, generazione e recovery, contratto ZDR effettivo (inclusa Temporary Output Storage disabilitata), verificabilità dell'endpoint, compatibilità dei parametri, riserva preventiva, cap rigido e contabilizzazione esatta di un costo non nullo con corretta semantica dei token di ragionamento. Questi prerequisiti della singola prova non certificano il profilo commerciale completo della #101. Business pubblica $5 minimi per ricarica e fee dell'8%, quindi circa $5,40 prima di eventuali imposte, se serve credito. Per evitare una seconda ricarica, verificare in sede di GO che l'eventuale saldo rimanga disponibile alla stessa organizzazione anche per il benchmark #101. Tenere separati budget, credenziali Test e prove del collaudo.

[Catalogo pubblico](https://openrouter.ai/api/v1/models) · [Endpoint 120B](https://eu.openrouter.ai/api/v1/models/openai/gpt-oss-120b/endpoints) · [Listino](https://openrouter.ai/pricing) · [Termini](https://openrouter.ai/terms/)

## Residui storici

- Primo E2E di ottobre, tre GET 404. Serve una fonte autorevole per l'ID originale. Il 25 ottobre, GET 404/404/200 e costo zero ricevuto, ma il tentativo continua a richiedere evidenza dell'endpoint originale e del ledger. Il binding datato già revisionato spiega la corrispondenza del modello, senza attestare la nuova provenienza.
- Gemma del 22 novembre, POST con 404 di routing e ledger non verificato nella ricevuta. I quattro tentativi Ant Digital dello stesso giorno hanno HTTP 429 e nessun generation ID utilizzabile, con hold rimasto attivo. Un nuovo collaudo non modifica né risolve questi esiti.

[Evidenza del 25 ottobre](openrouter-recovery-20261025.md) · [Cronologia #121](https://github.com/Scontismaart/Melpis/issues/121)
