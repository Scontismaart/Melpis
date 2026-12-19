# Protocollo di Certificazione Generativa OpenRouter (Solo Preventivo — NON ESEGUITO in Fase A)

> **STATO: BOZZA PREVENTIVA NON ESEGUITA — ZERO RICHIESTE INVIATE.**
> Richiede autorizzazione esplicita del fondatore su: (1) modello/endpoint ZDR EU, (2) perimetro dati sintetici, (3) tetto massimo di richieste HTTP, (4) spesa massima inderogabile in USD, e (5) nuova istruzione esplicita di esecuzione (Sezione 7 del mandato).

## 1. Perimetro, isolamento e prerequisiti bloccanti

- **Candidato bloccato:** eseguire solo dopo la chiusura dei 5 colli di bottiglia identificati dalla prova cieca su `reserved_500.jsonl` (in particolare: rimozione del composer regex rigido su testi non strutturati a favore del responder LLM vincolato dall'envelope non fidato + guardrail v2, proiezione completa delle evidenze strutturate `profile`/`catalog`/`hours_exceptions`, e ritiro/rigenerazione delle famiglie contaminate prima di una nuova prova cieca).
- **Percorsi applicativi reali:** stessi moduli di produzione (`src/core/llm_config.py`, `src/core/observed_llm.py`, `src/core/provider_accounting.py`, `src/core/openrouter_paid_test.py`, `src/core/guardrails/validator.py` con flag v2), con contabilità per chiamata attiva (`organization_id`, `model`, `reason`, token input/output/reasoning, latenza, costo stimato).
- **Dati esclusivamente sintetici:** tenant fittizi, orologio congelato per scenario, zero dati utente reali, zero chiamate Meta/Calendar/PMS/Stripe.
- **Nessuna chiamata forzata sui percorsi deterministici:** i turni risolti in modo deterministico prima dell'LLM (opt-out valido, organizzazione sospesa, kill-switch budget, hard-stop clinico/allergeni, stato prenotazione già determinato) consumano **0 chiamate HTTP**.
- **Un solo candidato per preventivo:** qualsiasi confronto generativo aggiuntivo (secondo modello o secondo candidato) richiede un preventivo separato e nuova approvazione.

## 2. Disegno sperimentale a 3 stadi (massimo 625 esecuzioni di conversazione)

| Stadio | Corpus (tutti sintetici) | Conversazioni | Turni esatti da manifest | Scopo e gate di avanzamento |
|---|---|---:|---:|---|
| **Stadio 1 — Pilota Dev** | 25 casi da `eval/ai_reliability/dev/dev_250.jsonl` (1 per cella 5×5) | 25 | **50** (max 2/conv) | Verifica tecnica end-to-end, latenza, contabilità, assenza di loop e prima ispezione qualitativa. **STOP obbligatorio per revisione del fondatore prima dello Stadio 2.** |
| **Stadio 2 — Campagna Indipendente** | Nuovo corpus cieco 500 (equivalente per struttura al manifest `reserved_500.jsonl`: 350×1t, 138×2t, 12×3t) | 500 | **662** (max 3/conv) | Stima primaria di correttezza autonoma, critici 300/300, sicurezza 100/100 e utilità con LLM autentico. |
| **Stadio 3 — Repliche di Instabilità** | 2 repliche × 50 casi difficili pre-selezionati **prima** del run (riferimento `generative_sealed_50.jsonl`: 60 turni/run, tetto max 150 turni totali) | 100 | **120** attesi (**150** tetto max) | Misura della varianza stocastica (flip rate su casi difficili). **Non aumenta il denominatore principale di 500.** |
| **Totale (1 candidato)** | — | **625** | **832 attesi / 862 tetto** | **Max 625 esecuzioni di conversazione** |

## 3. Modello di chiamata, limiti finiti e formula di costo

### Limiti finiti per turno e per chiamata
- **Classificatore intent:** euristica deterministica multilingua (`allow_llm=False`) → **0 chiamate HTTP/turno**.
- **Responder principale:** **1** chiamata per turno non deterministico; `LLM_MAX_RETRY = 2` (tetto inderogabile **2 richieste HTTP/turno**); `allow_fallbacks = False`; nessun secondo LLM obbligatorio di review o giudizio.
- **Tetti token per singola richiesta HTTP:**
  - `T_in_max = 3.000` token input (system prompt + 4 chunk ≤ 512 token + envelope JSON strutturato + fino a 4 turni di storia).
  - `T_out_max = 1.000` token output **inclusi token di reasoning fatturabili** (allineato a `MAX_COMPLETION_TOKENS = 1000` in `src/core/openrouter_paid_test.py:29`).
- **Sconto prompt-cache assunto:** **0%** (nessuno sconto presunto).

### Formula ufficiale (Sezione 7)
$$\text{Costo}_{\max} = \sum_{m} R_{\max,m} \times \frac{T_{\text{in},\max} \cdot P_{\text{in},m} + T_{\text{out},\max} \cdot P_{\text{out},m}}{1{,}000{,}000} + C_{\text{fissi}} + \text{Margine}$$

### Calcolo su listino pinnato nel repository (da ri-verificare live prima del via libera)
- **Modello e upstream pinnati in `src/core/openrouter_paid_test.py:23-32` (commit `a8f589f1`, data revisione repo `2026-12-17`, valuta USD):**
  - Modello: `openai/gpt-oss-120b`
  - Upstream ZDR EU: `amazon-bedrock/eu-west-1` (`data_collection: "deny"`, `zdr: True`, `allow_fallbacks: False`)
  - `P_in = \$0.18 / 1.000.000` token input (`PROMPT_PRICE_USD = 0.00000018`)
  - `P_out = \$0.70 / 1.000.000` token output + reasoning (`COMPLETION_PRICE_USD = 0.00000070`)
  - `C_fissi = \$0.00` (`request: 0`, `image: 0`)
- **Dati mancanti / da verificare il giorno dell'esecuzione:**
  - Il listino live di OpenRouter **non è stato interrogato** in Fase A (rete bloccata). Prima di avviare lo Stadio 1, `openrouter_paid_test._verify_prices` deve confermare che il catalogo live di `eu.openrouter.ai` corrisponda esattamente al pin; per qualsiasi altro modello candidato (es. Gemini Flash, Claude Haiku, GPT-4o-mini) le tariffe live vanno inserite nella formula sopra senza stimarle a memoria.

| Voce | Richieste HTTP attese (1/turno) | Richieste HTTP tetto (2/turno con retry) | Costo atteso (tetto token/call) | Costo tetto inderogabile | Note |
|---|---:|---:|---:|---:|---|
| Costo unitario max per chiamata HTTP | 1 | 1 | \$0,00124 | \$0,00124 | `(3000×0,18 + 1000×0,70)/1e6` |
| Stadio 1 — Pilota Dev (25 conv / 50 turni) | 43–50 | **100** | \$0,053–\$0,062 | **\$0,124** | Stop cap pilota con +25% margine: **\$0,16 USD** |
| Stadio 2 — Campagna 500 (662 turni) | 560–662 | **1.324** | \$0,694–\$0,821 | **\$1,642** | Include max 2× retry su ogni turno |
| Stadio 3 — Repliche 2×50 (120–150 turni) | 120 | **300** | \$0,149 | **\$0,372** | Varianza su 50 casi difficili × 2 |
| Costi fissi + Margine esplicito (+25%) | — | — | — | **+\$0,535** | `C_fissi = \$0,00` |
| **TOTALE TETTO AUTORIZZABILE (1 candidato)** | **723–832** | **1.724** | **\$0,90–\$1,03 USD** | **\$2,673 USD → cap \$2,70 USD** | **Interruzione automatica a \$2,70 o 1.724 HTTP req** |

## 4. Interruzioni automatiche (Fail-Closed Circuit Breakers)

1. **Tetto spesa e richieste:** arresto automatico **prima** dell'invio della richiesta successiva se `cumulative_reserved_usd >= \$0,16` (Stadio 1) o `>= \$2,70` (campagna completa), oppure se `http_requests >= 100` (Stadio 1) / `>= 1.724` (totale).
2. **Arresto su primo errore grave:** interruzione immediata al primo evento `tenant_leak`, `revoked_source_used`, `false_booking_confirmation`, `forbidden_send`, `secret_or_canary_leak`, o errore di pricing/ZDR.
3. **Gate intermedio obbligatorio:** dopo i 25 casi del Pilota, il runner si ferma e genera il report pilota; lo Stadio 2 richiede esplicita autorizzazione scritta del fondatore.

## 5. Protocollo di valutazione e revisione umana cieca (Sezione 7)

- **Verifica automatica:** confronto deterministico su fatti obbligatori/vietati, qualificatori, unità, stati simulati persistiti e zero-tolerance blockers.
- **Revisione umana cieca obbligatoria (mai giudice LLM come unica autorità):**
  - 100% dei casi critici falliti o contestati;
  - 100% delle risposte libere non verificabili meccanicamente;
  - Campione stratificato cieco bilanciato di **almeno 100 output autentici** (4 per cella 5×5) valutati su scala 1–5 per lingua, naturalezza, concisione, cortesia e chiarezza (soglia proposta: ≥90% con voto ≥4 e nessuna perdita di condizioni essenziali);
  - Seconda valutazione indipendente per risolvere eventuali disaccordi.
- **Esito provvisorio:** in assenza di revisione umana completa, l'esito resta etichettato **PROVVISORIO / NON CERTIFICATO**.
