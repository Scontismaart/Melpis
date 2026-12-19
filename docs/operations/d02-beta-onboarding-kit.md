# D02 — Beta Onboarding Kit & Daily Ops Runbook (#102)

**Status: Kit operativo pronto in Fase A; attivazione clienti reali riservata alla Fase B dopo chiusura #97, #98 e go/no-go #101.**

Questo kit standardizza l'onboarding assistito dei primi **3-5 clienti beta** in modalità leggera (nessun portale enterprise aggiuntivo, operatività gestibile dal founder in pochi minuti al giorno).

---

## 1. Perimetro e confini per verticale (obbligatorio prima dell'attivazione)

Prima di ammettere un'attività alla beta privata, verificare il verticale e concordare per iscritto cosa fa e cosa NON fa Melpis:

| Verticale | Risposte FAQ / RAG | Prenotazione automatica AI | Comportamento obbligatorio su richieste booking/sensibili |
| --- | --- | --- | --- |
| **Ristorazione / Pizzeria / Bar** | Sì | Solo se opt-in esplicito configurato (capienze/catalogo pubblicati) | Senza opt-in, o su richiesta ambigua/piena -> handoff `PENDING_STAFF` |
| **Parrucchiere / Estetica / Barber** | Sì | No (default V1) | Raccolta info + handoff a operatore (`PENDING_STAFF`) |
| **Hotel / B&B / Ospitalità** | Sì | No (default V1) | Info struttura/servizi + handoff a reception (`PENDING_STAFF`) |
| **Studi medici / Dentisti / Sanità** | **No** (hard-blocked) | **Vietato** | Blocco privacy immediato (`medical_handoff`) -> passaggio diretto a operatore umano |
| **Altre PMI / Professionisti** | Sì (FAQ + documenti caricati) | No | Info + escalation manuale |

**Regola di selezione beta consigliata:** partire con **3-5 attività non sanitarie** (es. 2 ristoranti + 2-3 attività servizi/professionisti) con volumi gestibili e titolare raggiungibile su WhatsApp/email.

---

## 2. Procedura di Onboarding Assistito (30-45 minuti per cliente)

### Pre-call (operatore Melpis, 10 min)
1. Creare/verificare l'organizzazione beta e il piano/quota assegnati. In Fase A (`free_only`) il runtime opera con `MELPIS_AI_SPEND_MODE=off` (e `stop` come kill switch globale); quando `#101` abiliterà il profilo AI commerciale a pagamento, configurare `MELPIS_AI_SPEND_MODE=bounded` insieme a `MELPIS_AI_GLOBAL_USD` e `MELPIS_AI_TENANT_USD_<ORG_UUID_HEX_UPPER>=<es. 5.00>`.
2. Verificare che l'account `owner` del cliente abbia completato registrazione/invito con **MFA obbligatoria** attiva.
3. Preparare 1-2 documenti puliti del cliente (es. listino prezzi o menu PDF <= 10 MB, senza dati personali di terzi).

### Call guidata con il titolare (20-30 min)
1. **Profilo AI (`/app/ai-settings`)**:
   - Impostare nome attività, verticale corretto, orari, indirizzo, tono, servizi principali, lingue supportate e regole di escalation personalizzate.
   - Verificare il fuso orario in Impostazioni -> Generale (es. `Europe/Rome`).
2. **Knowledge Base (`/app/documents`)**:
   - Caricare 1-2 PDF/TXT essenziali e verificare il conteggio chunk + rispetto quota piano.
   - Eseguire 3 domande reali nella chat/preview (1 FAQ orari, 1 domanda su un dettaglio nel PDF, 1 richiesta fuori perimetro che deve attivare l'escalation).
3. **Canale WhatsApp & Google Calendar (opzionale)**:
   - Collegare il numero WhatsApp Business del cliente (o verificare lo stato connessione) e fare 1 messaggio reale di prova.
   - Se il cliente usa Google Calendar, verificare la modalità scelta (`internal` o `internal_calendar_sync`; lasciare `google_authoritative` solo se esplicitamente testato).
4. **Addestramento rapido del titolare (5 min)**:
   - Mostrare la vista **Inbox**: come riconoscere una conversazione `PENDING_STAFF`, cliccare **Prendi in carico (`claim`)**, inviare una risposta manuale e chiudere il ticket.
   - Mostrare cosa succede se un cliente scrive `STOP` (opt-out automatico e definitivo lato marketing) o `OPERATORE` (handoff immediato).
   - Fornire il contatto diretto del founder per segnalazioni durante la beta.

### 2.1 Dati critici, verifica manuale delle fonti e gestione attività con sole scansioni (OCR)

Melpis scarta sempre i PDF originali dopo estrazione e indicizzazione (`originals_retained=false`): non esiste conservazione permanente degli allegati originali lato server. Prima di autorizzare le risposte automatiche per una nuova attività beta:

1. **Dati critici in sorgente strutturata (`dati_struttura` / Profilo AI — Priorità 1)**:
   - Inserire sempre nel profilo gli orari ordinari, l'indirizzo, le policy essenziali (animali, parcheggio, preavviso disdetta) e, per eventuali festività/chiusure straordinarie, righe esplicite con data ISO (`Eccezione straordinaria YYYY-MM-DD: chiuso ...`).
   - Per i listini ricorrenti (prezzi, codici servizio, unità/valuta EUR, supplementi, durate), privilegiare una tabella testuale pulita (`Codice | Servizio | Prezzo | EUR | Condizioni`) controllata insieme al titolare.
2. **Checklist di verifica manuale delle fonti (prima del go-live del tenant)**:
   - [ ] Nessun documento marcato `ocr_review_required=true` o `stato != indicizzata` tra le fonti critiche.
   - [ ] Verifica cifra-per-cifra su almeno 5 tariffe chiave, 1 supplemento/condizione e 1 eccezione oraria rispetto al listino del titolare.
   - [ ] Verifica di 1 caso di disambiguazione (es. domanda generica `"Quanto costa?"`) e 1 caso fuori perimetro (`OPERATORE` / `STOP`).
3. **Cosa accade se un'attività dispone SOLO di PDF scansionati / immagini**:
   - Con la policy di sicurezza AI V2 (`MELPIS_AI_REL_RUNTIME_V2=true` + `MELPIS_AI_REL_GUARDRAILS_V2=true`), l'OCR automatico su scansioni non è certificato per pubblicare cifre o condizioni critiche senza revisione: `DocumentPublication` marca automaticamente i chunk provenienti da pagine scansionate (`ocr_pages > 0`) con `ocr_review_required=true` (non sovrascrivibile dal client) e il retrieval blocca l'uso automatico della scansione (`source_review_required`), instradando la richiesta allo staff (`PENDING_STAFF`) invece di rischiare un prezzo errato.
   - **Procedura operativa di bonifica (5-10 min durante l'onboarding)**:
     1. Chiedere al titolare un export digitale nativo (PDF testuale, DOCX, TXT/CSV) oppure trascrivere insieme al titolare le righe critiche del listino (codice, nome, importo EUR, condizioni) verificandole cifra per cifra sulla scansione originale.
     2. Sostituire la scansione tramite il flusso di reindicizzazione/sostituzione esistente (`/reindicizza` / `replace_document_id`), che aggiorna atomicamente la `revision`, incrementa `knowledge_epoch`, svuota `faq_cache` e rimuove il flag `ocr_review_required` (`ocr_pages=0`).
     3. Eseguire 3 domande di controllo in preview per confermare che le tariffe verificate vengano recuperate correttamente e che i vecchi replay vengano invalidati.
   - **Limiti espliciti**: una revisione manuale mitiga il rischio operativo sui primi 3-5 clienti beta, ma non trasforma la pipeline OCR automatica in certificata; non caricare mai scansioni originali dei clienti su servizi OCR/LLM esterni di terze parti.

---

## 3. Rehearsal Escalation & AI Kill Switch (3 livelli)

Eseguire questa prova su un tenant di test prima di collegare il primo cliente reale:

| Livello | Scope | Come attivarlo | Effetto atteso | Ripristino |
| --- | --- | --- | --- | --- |
| **Livello 1 — Conversazione** | Singola chat | Operatore clicca `Prendi in carico` in Inbox | L'AI non risponde più su quella chat; lo staff risponde manualmente | Chiusura/risoluzione conversazione |
| **Livello 2 — Singolo Tenant** | 1 organizzazione | `UPDATE organizations SET ai_accounting_blocked = TRUE WHERE id = '<ORG_UUID>';` | Blocco immediato generazioni AI per quel tenant; dashboard, Inbox e risposte manuali restano 100% operative | Dopo verifica causa, `SET ai_accounting_blocked = FALSE` |
| **Livello 3 — Kill Switch Globale** | Tutto il VPS | Impostare `MELPIS_AI_SPEND_MODE=stop` in `.env.production` e riavviare solo `api` mantenendo env e overlay attivi: `docker compose --env-file .env.production --profile jobs -f compose.production.yml [-f compose.inf01.candidate.yml] up -d api` | Zero nuove chiamate LLM per tutti i tenant; webhook ACK, Inbox e operazioni manuali restano attivi | Ripristinare il valore operativo corrente (`off` in profilo `free_only`, oppure `bounded` dopo attivazione profilo commerciale `#101`) e rieseguire lo stesso comando `docker compose ... up -d api` |

> **Nota operativa:** Non modificare mai a caldo `MELPIS_AI_GLOBAL_USD` o `MELPIS_AI_TENANT_USD_*` mentre worker esterni sono attivi; con il runtime single-process Compose, ricreare `api` con tutti i `-f` attivi (incluso `compose.inf01.candidate.yml` se l'embedding condiviso è abilitato) drena e ricarica la policy senza perdere la rete `embedding_private`.

---

## 4. Pack SQL Operativo in Sola Lettura (Costi, Salute, Feedback per Tenant)

Tutte le query seguenti sono **strettamente READ-ONLY**, non espongono testi di conversazioni clienti né segreti e usano lo schema reale PostgreSQL (A03/A04/Inbox).

### 4.1 Stato tenant, piano, quota AI e blocchi attivi
```sql
SELECT
    id AS organization_id,
    name,
    plan,
    subscription_status,
    messages_used_this_period,
    messages_limit,
    current_period_end,
    ai_accounting_blocked
FROM public.organizations
ORDER BY created_at DESC;
```

### 4.2 Spesa AI mensile UTC verificata vs hold pendenti per tenant (evidenze A03 — inclusi hold aperti di mesi precedenti)
```sql
WITH dispatches AS (
    SELECT
        d.organization_id,
        d.attempt_id,
        d.details->>'budget_month' AS budget_month,
        (d.details->>'budget_hold_usd')::numeric AS held_usd
    FROM public.provider_attempt_evidence d
    WHERE d.event_type = 'dispatch_authorized'
      AND d.details ? 'budget_hold_usd'
),
verified AS (
    SELECT
        e.organization_id,
        e.attempt_id,
        min((e.details->>'provider_cost_usd')::numeric) AS actual_usd
    FROM public.provider_attempt_evidence e
    JOIN public.provider_attempt_runtime r
      ON r.attempt_id = e.attempt_id
     AND r.organization_id IS NOT DISTINCT FROM e.organization_id
     AND r.dispatch_state = 'verified'
     AND r.lease_epoch = e.lease_epoch
     AND r.generation_id = e.details->>'generation_id'
    WHERE e.event_type = 'openrouter_generation_verified'
      AND e.details->>'cost_currency' = 'USD'
      AND EXISTS (
          SELECT 1
          FROM public.provider_attempt_evidence a
          WHERE a.organization_id IS NOT DISTINCT FROM e.organization_id
            AND a.attempt_id = e.attempt_id
            AND a.worker_id = e.worker_id
            AND a.lease_epoch = e.lease_epoch
            AND a.event_type = 'attempt_reconciled'
            AND a.details->>'source' = 'openrouter_generation_api'
      )
    GROUP BY e.organization_id, e.attempt_id
)
SELECT
    d.organization_id,
    count(*) AS total_dispatches,
    count(v.attempt_id) AS verified_dispatches,
    round(COALESCE(sum(v.actual_usd), 0), 6) AS verified_usd,
    round(COALESCE(sum(CASE WHEN v.attempt_id IS NULL THEN d.held_usd ELSE 0 END), 0), 6) AS open_hold_usd
FROM dispatches d
LEFT JOIN verified v
  ON v.organization_id IS NOT DISTINCT FROM d.organization_id
 AND v.attempt_id = d.attempt_id
WHERE d.budget_month = to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM')
   OR v.attempt_id IS NULL
GROUP BY d.organization_id
ORDER BY verified_usd DESC, open_hold_usd DESC;
```

### 4.3 Tentativi provider non risolti (`uncertain` / bloccati)
```sql
SELECT
    organization_id,
    dispatch_state,
    count(*) AS attempts,
    min(updated_at) AS oldest_update
FROM public.provider_attempt_runtime
WHERE dispatch_state <> 'verified'
GROUP BY organization_id, dispatch_state
ORDER BY oldest_update ASC;
```

### 4.4 Salute code webhook, messaggi in errore/dead-letter ed escalation aperte (ultime 24h)
```sql
-- Webhook inbox pendenti o falliti
SELECT channel, status, count(*) AS total, min(created_at) AS oldest
FROM public.meta_webhook_inbox
WHERE status <> 'completed'
GROUP BY channel, status;

-- Messaggi con dead_letter_count > 0 o errori nelle ultime 24h
SELECT organization_id, status, handling_type, count(*) AS total
FROM public.messages
WHERE created_at >= now() - interval '24 hours'
  AND (dead_letter_count > 0 OR error_code IS NOT NULL)
GROUP BY organization_id, status, handling_type
ORDER BY total DESC;

-- Conversazioni in attesa operatore (PENDING_STAFF)
SELECT organization_id, count(*) AS pending_staff_conversations, min(pending_staff_at) AS oldest_pending
FROM public.conversations
WHERE ticket_status = 'PENDING_STAFF'
  AND deleted_at IS NULL
GROUP BY organization_id
ORDER BY oldest_pending ASC;
```

### 4.5 Qualità risposte AI (feedback 👍 / 👎 negli ultimi 7 giorni)
```sql
SELECT
    organization_id,
    value,
    count(*) AS total
FROM public.message_feedback
WHERE created_at >= now() - interval '7 days'
GROUP BY organization_id, value
ORDER BY organization_id, value;
```

---

## 5. Checklist Operativa Giornaliera Beta (5 minuti al mattino)

1. **Uptime & Salute container**: verificare che il monitor esterno (`/api/health` + `/api/health/live`) non segnali alert e `docker compose --env-file .env.production --profile jobs -f compose.production.yml [-f compose.inf01.candidate.yml] ps` mostri tutti i servizi (`caddy`, `web`, `api`, `supervisor`, `valkey` ed eventuale `embedding`) `healthy`.
2. **Spesa AI & Blocchi**: eseguire le query `4.1`, `4.2` e `4.3` — verificare che nessun tenant si avvicini al cap senza motivo e che non esistano tentativi `uncertain` fermi da > 1 ora.
3. **Code & Escalation**: eseguire `4.4` — verificare `meta_webhook_inbox` pulita, zero `dead_letter_count` anomali e nessuna conversazione `PENDING_STAFF` dimenticata dal cliente.
4. **Backup notturno**: verificare che il backup giornaliero su R2 EU sia presente con timestamp odierno e dimensione coerente.
5. **Feedback clienti**: controllare `4.5` (eventuali 👎) e annotare 1 azione correttiva (profilo, documento mancante o bug) nel log sanitizzato sotto.

---

## 6. Template Log Feedback Beta (sanitizzato — ZERO PII clienti)

Compilare 1 riga per segnalazione (mai incollare numeri di telefono, nomi clienti finali o token):

```markdown
| Data | Tenant (ID breve / Verticale) | Categoria (FAQ / RAG / Booking / Escalation / UI / Billing) | Severità (P0/P1/P2) | Sintomo (sanitizzato) | Azione correttiva | Stato |
| --- | --- | --- | --- | --- | --- | --- |
| YYYY-MM-DD | org-xxxx / ristorante | RAG | P2 | Risposta vaga su orario chiusura festivo | Aggiunta sezione orari festivi nel PDF | Risolto |
```

## 7. Criterio di uscita dalla Beta Privata (#102)

La #102 è considerata superata (in Fase B) dopo almeno **7-14 giorni continuativi** con 3-5 attività beta reali, zero incidenti di isolamento tenant o doppi addebiti/invii, costi AI per tenant coerenti con i margini dei piani, escalation umana sempre funzionante e feedback consolidato dai titolari.
