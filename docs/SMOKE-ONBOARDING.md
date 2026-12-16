# Smoke Test — Onboarding & Configurazione AI (V1)

Procedura aggiornata per verificare manualmente il flusso di onboarding e configurazione AI di un'organizzazione beta senza utilizzare credenziali legacy (`API_KEY_SERVICE` è stato dismesso).

## Prerequisiti

1. Stack applicativo avviato (locale o staging) con schema DB migrato fino all'ultima migrazione approvata (`115` su baseline corrente o `122` dopo cutover C01).
2. `GET /api/health` e `GET /api/health/live` rispondono `200 OK`.
3. Un utente `owner` registrato/invitato su Supabase Auth con MFA abilitata, associato all'organizzazione di prova A (e una seconda organizzazione B per il controllo di isolamento tenant).

## Passi di verifica

1. **Accesso autenticato (JWT + MFA)**:
   - Aprire `/login.html`, effettuare il login con l'account `owner` dell'organizzazione A e completare la verifica MFA.
   - Verificare il redirect su `/app/` e la presenza del nome organizzazione corretto in sidebar.
   - Verificare che `/app/onboarding` reindirizzi in modo pulito alle impostazioni AI integrate (`/app/ai-settings`), dove risiede la configurazione del profilo aziendale.

2. **Salvataggio profilo attività (`onboarding_profiles` -> `organizations.business_profile`)**:
   - Compilare verticale, nome attività, orari, tono, servizi, lingue supportate e regole di escalation, quindi salvare.
   - Verificare in DB (solo lettura):
     ```sql
     SELECT organization_id, verticale, nome_attivita, lingue_supportate, lingua_default
     FROM onboarding_profiles
     WHERE organization_id = '<ORG_A_UUID>';

     SELECT id, business_profile->>'nome' AS nome, business_profile->>'verticale' AS verticale
     FROM organizations
     WHERE id = '<ORG_A_UUID>';
     ```
   - Verificare la registrazione dell'evento di audit su `event_log` (`tipo_evento = 'onboarding'`).

3. **Isolamento multi-tenant (Invariante 1)**:
   - Accedere con un utente `owner` dell'organizzazione B.
   - Verificare che `GET /api/onboarding/profilo` restituisca `{"profilo": null}` (o solo il profilo di B) e che il salvataggio del profilo di B non alteri in alcun modo i dati o i documenti di A.

4. **Knowledge Base RAG (PDF/TXT)**:
   - Dalla vista Documenti caricare un PDF/TXT sintetico entro la quota del piano.
   - Verificare l'indicizzazione dei chunk (`GET /api/documenti` e `GET /api/documenti/limiti`), quindi eseguire una domanda sul contenuto caricato e verificare che la risposta usi i soli chunk dell'organizzazione A (zero leak verso B).

5. **Preview AI & Budget/Accounting**:
   - In ambiente con provider AI attivo in profilo `free_only` (`MELPIS_AI_SPEND_MODE=off`), generare una preview da Impostazioni AI e verificare risposta coerente con profilo + documenti + registrazione dell'evidenza in `provider_attempt_evidence`. (In Fase A `MELPIS_AI_SPEND_MODE=bounded` è riservato al contratto isolato `#121`; per i tenant commerciali entrerà in vigore dopo il GO `#101`.)
   - Con `MELPIS_AI_SPEND_MODE=stop`, verificare che la generazione AI fallisca chiuso senza inviare chiamate al provider, mentre salvataggio profilo, documenti e operazioni manuali in Inbox restano disponibili.

6. **Escalation & Inbox HITL**:
   - Aprire la vista Inbox, prendere in carico (`claim`) una conversazione in stato `PENDING_STAFF` e verificare che lo staff possa gestire manualmente la conversazione anche a quota AI esaurita o con AI bloccata.

## Criteri di fallimento immediato

- Qualsiasi dato (profilo, documento, conversazione) dell'org A visibile all'org B.
- Richiesta di chiavi statiche `API_KEY_SERVICE` o bypass JWT/MFA in UI.
- Generazione AI consentita quando `MELPIS_AI_SPEND_MODE=stop` o `ai_accounting_blocked = TRUE`.
- Risposta AI che dichiara confermata una prenotazione senza persistenza DB verificata.

Per il kit completo di onboarding assistito dei primi 3-5 clienti beta vedere [operations/d02-beta-onboarding-kit.md](operations/d02-beta-onboarding-kit.md).
