# C03 Meta WhatsApp Cloud API — Staging E2E & Provider Commissioning Runbook (#98)

**Status: Preparazione offline completata (Fase A); certificazione operativa live in attesa di endpoint HTTPS pubblico (Fase B).**

Questo runbook copre la verifica end-to-end del canale WhatsApp Cloud API su ambiente staging con numero Meta Test/Sandbox e integra il piano Google Calendar in [b01-google-staging-e2e.md](b01-google-staging-e2e.md). Non richiede di rieseguire le certificazioni software già valide offline.

## 1. Confine Fase A (già verificato offline) vs Fase B (richiede endpoint pubblico)

| Area | Già verificato offline (non ripetere senza modifiche al codice) | Richiede Fase B (VPS + HTTPS + credenziali Meta/Google live) |
| --- | --- | --- |
| Firma HMAC-SHA256, handshake `hub.verify_token`, limite 5 MB, payload malformati | `tests/whatsapp/test_router.py`, `tests/whatsapp/test_main_integration.py` | Consegna reale da Meta Developers Webhook UI verso `https://<host>/webhooks/whatsapp` |
| Fast ACK + coda durevole `meta_webhook_inbox` + `WebhookInboxWorker` | `tests/whatsapp/test_webhook_inbox_integration.py`, `tests/whatsapp/test_c03_meta_offline_e2e.py` | Latenza reale ACK `< 500 ms` misurata dai log Caddy/Meta |
| Deduplica replay `wam_id`, opt-out `STOP` fail-closed + audit, escalation `OPERATORE` + claim + `sending_ambiguous` | `tests/whatsapp/test_consent.py`, `tests/whatsapp/test_inbound_processor_p0.py`, `tests/whatsapp/test_hitl_repository.py`, `tests/whatsapp/test_c03_meta_offline_e2e.py` | Prova E2E su 1 numero WhatsApp Test con telefoni di prova autorizzati (allowlist positiva e negativa) |
| Delivery status (`sent`/`delivered`/`read`/`failed`) e correlazione `meta_message_id` | `tests/whatsapp/test_apply_status_update.py`, `tests/whatsapp/test_client.py` | Receipt reali Meta Graph API sul numero sandbox |
| Google Calendar OAuth, free/busy, DST, authority modes, revoke/reconnect | 16 suite offline in `tests/core/calendar/` e `tests/core/bookings/` | Consenso OAuth reale (Test user) + ciclo create/read/update/delete/revoke su calendario sintetico |

## 2. Prerequisiti di Fase B (staging pubblico)

1. VPS attivo con TLS valido (`Caddyfile.temporary` o `Caddyfile.final`), `GET /api/health` e `GET /api/health/live` verdi.
2. App Meta in modalità Test/Sandbox con:
   - `META_APP_SECRET`, `META_VERIFY_TOKEN` (env applicative verificate da `release_preflight.py`) e credenziali per-tenant (`phone_number_id`, token Meta cifrato con `ENCRYPTION_KEY`) isolati sullo staging;
   - `META_WEBHOOK_URL=https://<staging-host>/webhooks/whatsapp` registrato con sottoscrizione al campo `messages`;
   - allowlist destinatari test configurata su Meta Developers e sul tenant staging (1 numero autorizzato + 1 numero non autorizzato per la prova negativa).
3. Tenant staging dedicato con `MELPIS_AI_SPEND_MODE=off` sotto policy `free_only` (oppure `MELPIS_AI_SPEND_MODE=stop` per testare il blocco fail-closed delle generazioni AI senza toccare il fast-path/escalation). Nota: in Fase A `MELPIS_AI_SPEND_MODE=bounded` è riservato esclusivamente al contratto isolato `#121` (`paid-test`); l'attivazione dei cap USD commerciali multi-tenant resta subordinata al GO di `#101`.
4. Autorizzazione esplicita dell'operatore prima di inviare messaggi reali verso numeri di prova.

## 3. Sequenza di esecuzione staging (Meta WhatsApp)

1. **Handshake & sicurezza ingresso**:
   - Verificare la challenge `GET /webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...` dalla console Meta.
   - Inviare una richiesta `POST /webhooks/whatsapp` con firma `X-Hub-Signature-256` errata: verificare HTTP `401`/`403` e zero righe in `meta_webhook_inbox`.
   - Confermare dai log Caddy/API che il `POST` valido riceve HTTP `200` in `< 500 ms` prima di qualsiasi chiamata LLM (Invariante 3).
2. **Inbound -> Worker -> Outbound su numero allowlisted**:
   - Inviare un messaggio WhatsApp reale dal telefono test autorizzato (es. domanda orari / richiesta info).
   - Verificare in DB: `meta_webhook_inbox.status = 'completed'`, `messages` salvato con `organization_id` corretto, risposta recapitata sul telefono test e correlazione `meta_message_id` + aggiornamento stato (`sent`/`delivered`/`read`).
3. **Prova negativa sandbox allowlist**:
   - Inviare o tentare un invio verso numero non in allowlist: verificare rifiuto fail-closed lato Meta/app senza loop di retry infiniti e senza leak di token nei log.
4. **Opt-out `STOP` fail-closed e idempotenza (Invariante 6)**:
   - Inviare `STOP` dal telefono test: verificare persistenza evento su `contact_consent_log`, stato consenso aggiornato, audit registrato e blocco di eventuali invii marketing/outbound successivi.
   - Re-inviare lo stesso `STOP` (o evento duplicato/stale): verificare idempotenza senza errori né doppi invii.
5. **Escalation `OPERATORE` + HITL (Invariante 11)**:
   - Inviare `OPERATORE` dal telefono test: verificare transizione conversazione in stato `PENDING_STAFF`, notifica/visibilità nella Inbox dashboard, `claim` da parte dell'operatore autenticato e invio risposta manuale con recapito sul telefono.
6. **Replay, freshness (`MELPIS_META_RESUME_AFTER`) e recovery da restart**:
   - Simulare/verificare la consegna di un webhook con lo stesso `wam_id`: confermare zero risposte duplicate (Invariante 4).
   - Riavviare il container `api` durante/dopo elaborazione: verificare che il worker riparta senza creare doppi invii e che eventuali righe in stato `sending_ambiguous` vengano riconciliate/segnalate senza invio doppio.
   - Documentare l'uso di `MELPIS_META_RESUME_AFTER` (timestamp UTC ISO-8601) per ignorare backlog stantio dopo un fermo programmato.

## 4. Checklist di Commissioning Provider (C05 / A06 — Meta & Google Calendar)

Prima di dichiarare chiusa la #98 per la beta privata, compilare e archiviare i riferimenti (senza token né PII clienti):

- [ ] **Meta App & Webhook**: App ID, WABA ID test, `phone_number_id` test, timestamp handshake `200`, latenza ACK P95 `< 500 ms`.
- [ ] **Meta Inbound/Outbound**: ID correlazione (`organization_id`, `conversation_id`, `message_id`, `trace_id`) per 1 turno riuscito, 1 `STOP`, 1 `OPERATORE` + risposta manuale, 1 replay deduplicato, 1 test allowlist negativa.
- [ ] **Meta Data & Privacy (A06)**: verifica che nessun `access_token` o `app_secret` compaia in log applicativi, risposte HTTP o dump diagnostici; verifica retention e cancellazione contatto test.
- [ ] **Google Cloud OAuth & Calendar**: Client ID web staging, redirect URI HTTPS registrata (`https://<host>/api/calendar/oauth2callback`), entrambi gli scope concessi (`calendar.events` e `calendar.events.freebusy`), test user autorizzato.
- [ ] **Google E2E Receipts**: ricevute di connessione, create/read/update/delete su 1 evento sintetico approvato, matrice free/busy + DST (23h/25h) + provider unknown fail-closed, revoke + reconnect (nuova epoch).
- [ ] **Rollback & Cleanup**: conferma eliminazione esplicita dell'evento sintetico Google e rimozione/isolamento dei dati di test dal DB staging.

## 5. Criterio Go / No-Go #98

La #98 è **certificata** solo quando entrambe le sezioni (Meta WhatsApp e Google Calendar) hanno ricevute tracciabili sull'ambiente staging pubblico con zero invii duplicati, zero leak di segreti e opt-out/escalation verificati. Fino ad allora la #98 resta aperta come attività operativa di Fase B.
