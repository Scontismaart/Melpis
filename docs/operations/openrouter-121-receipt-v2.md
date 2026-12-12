## Nuova prova receipt-v2 per la #121

Il 12 dicembre 2026 la [pagina ufficiale del modello](https://openrouter.ai/openai/gpt-oss-120b/providers) ha pubblicato, nello stesso record, i seguenti dati. Per ripetere il controllo, individuare il record con statistiche nella risposta HTTPS della pagina e verificare sia `id` sia `stats.endpoint_id`. La pagina del [modello](https://openrouter.ai/openai/gpt-oss-120b) offre un secondo riscontro della stessa fonte.

| Campo | Valore |
|---|---|
| id e stats.endpoint_id | `eda49f69-50b8-4385-9ecd-8452c15a8253` |
| model.slug | `openai/gpt-oss-120b` |
| provider_slug | `amazon-bedrock/eu-west-1` |
| provider_region | `eu-west-1` |
| provider_model_id | `openai.gpt-oss-120b-1:0` |
| variant | `standard` |
| is_zdr | true |

Questo riscontro pubblico è una fotografia del catalogo. Il formato della pagina può cambiare. Il runtime non interpreta HTML e non apprende ID da una nuova ricevuta. Prima del GO riconfermare la mappatura e confrontarla con il [catalogo UE](https://eu.openrouter.ai/api/v1/models/openai/gpt-oss-120b/endpoints) e il [registro ZDR](https://eu.openrouter.ai/api/v1/endpoints/zdr). In caso di discordanza fermarsi. Il pin è compreso nell'hash della rotta autorizzata. I tentativi precedenti conservano la propria semantica. Il dato edge `region` non prova la regione del provider.

Per la nuova prova il campo decisivo della [Generation API](https://openrouter.ai/openapi.json) è `provider_responses[0].endpoint_id`. Deve esserci un solo tentativo riuscito, coerente con provider, modello, workspace, regione dati e assenza di BYOK. Un eventuale `endpoint_tag` discordante blocca la prova. Anche la disponibilità degli ID interni e dei contatori nativi resta da dimostrare con il Test. Contatori accessori assenti o nulli non valgono zero.

Il [tier effettivo](https://openrouter.ai/docs/guides/features/service-tiers) deve risultare da Generation o dalla risposta Chat autenticata della stessa generazione. Se manca in entrambe, è discordante o è soltanto richiesto, il tentativo resta bloccato. Il ledger registra la fonte. La transazione verifica la prova del guasto controllato, il costo esatto già osservato nella Chat e la corrispondenza con il worker e l'epoch di dispatch originali. Una risposta di errore con ID non è un guasto controllato. I dettagli diagnostici del lookup si limitano agli stati HTTP, a indicatori booleani e ai nomi predefiniti dei campi mancanti o nulli.

Il runner mantiene il claim originale intatto. Solo con nuovo GO, dopo il preflight e in presenza del claim precedente nello stesso workspace, la conferma `AUTORIZZO UNA POST MELPIS 121 receipt-v2` riserva una singola prova distinta. Nessuna rotazione automatica. Restano validi il [protocollo operativo](openrouter-121-phase-2b.md), il budget stimato di 0,00250 USD, il tetto operativo di 0,01 USD e la verifica finale del consumo presso OpenRouter. Nessuna seconda POST in caso di esito incerto.

La [diagnosi del 400](openrouter-121-http-400-diagnosis.md) resta storica. La GET autenticata del 12 dicembre alle 11:07 ora di Roma ha restituito 404. La causa esatta del rifiuto resta ignota. La prova offline con PostgreSQL 16, provider simulato, lease reale, lookup 404 seguito da 200 e tier solo in Chat ha prodotto un unico audit, sblocco e replay idempotente senza ulteriori lookup. B3 e B4 richiedono ancora evidenza autentica. I gate commerciali della #101 restano obbligatori.
