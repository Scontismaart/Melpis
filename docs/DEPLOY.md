# Deploy produzione e staging — singolo VPS europeo con Docker Compose

Questa procedura non crea risorse cloud e non autorizza addebiti. Il target
raccomandato per V1/beta (3–5 attività) è **un unico VPS europeo Ubuntu 24.04
(`amd64` o `arm64`, 4 vCPU / 8 GB RAM / ≥75 GB NVMe, es. OVH VPS-2 o Hetzner
CX33)** sempre acceso, con database gestito separato su **Supabase UE**. Oracle
Cloud Always Free resta solo un'alternativa opzionale non prioritaria, soggetta
a capacità e reclamation. Piani con sleep o senza worker persistenti non bastano.

## Architettura

- **Caddy** è l'unico servizio esposto (porte 80/443), gestisce TLS automatico,
  header di sicurezza, log redatti e proxy same-origin verso `web` e `api`. È
  fissato a `172.30.0.2` fuori dal range dinamico di `app_internal`
  (`TRUSTED_PROXY_CIDRS=172.30.0.2/32`).
- **web (Nginx)** serve landing, dashboard (`/app/`) e pagine legali renderizzate
  a runtime da `.runtime/legal.env` senza accesso ai segreti applicativi né a Valkey.
- **api (FastAPI, `--workers 1`, `MELPIS_COMPOSE_RUNTIME=true`)** esegue API,
  webhook e i quattro loop asincroni in-process (`inbox_task`, `inbound_task`,
  `retry_task`, `governance_task`) con healthcheck congiunto su `/api/health` e
  `/api/health/live` (fail-closed dopo 300s senza progresso). Non avviare
  `run_inbound_processor.py` o `run_retry_worker.py` accanto al Compose.
- **supervisor** (`--profile jobs`) gira su rete dedicata `supervisor_egress` con
  solo il secret file `.runtime/supervisor.dsn` (nessun `env_file` applicativo),
  libera i claim stale e aggiorna `/tmp/reap.ok` per l'healthcheck.
- **valkey** gira su rete interna isolata `cache_private` (non raggiungibile da
  `web`), con utente non privilegiato `valkey`, AOF e `maxmemory-policy noeviction`.
- **embedding** (overlay `compose.inf01.candidate.yml`) esegue un singolo encoder
  privato ONNX FP32 precaricato su rete `embedding_private`, senza download a
  runtime né fallback locale.
- **Supabase UE** fornisce PostgreSQL 17, pgvector e Auth via TLS `verify-full`.

Il manifest `compose.production.yml` non monta il sorgente, richiede riferimenti
OCI `repository@sha256:<64-hex>` emessi dal workflow CI (tag e `latest` sono
rifiutati dal preflight), usa processi non privilegiati, filesystem `read_only`,
limiti risorse e rotazione log. Solo Caddy pubblica 80/443.

## Preparazione

1. **Database e migrazioni**: verificare progetto Supabase UE, identità TLS
   `verify-full`, ruoli e storico migrazioni. Per il cutover Staging SQL115→122
   seguire il manifest ordinato e i sette hash verificati in
   `docs/operations/c01-staging-cutover-116-122.md` esclusivamente dopo GO
   separato e cattura della baseline pulita (`scripts/c01_staging_snapshot.py`).
   Non avviare la nuova release contro uno schema non allineato.
2. **Collaudo trasporto Staging isolato (prima della readiness commerciale)**:
   per verificare VPS, HTTPS, Caddy, cookie, Valkey e DB Staging senza credenziali
   provider né job attivi (`MELPIS_BACKGROUND_JOBS_ENABLED=false`, senza
   `--profile jobs`), eseguire il preflight dedicato in sola lettura:

   ```bash
   python3 scripts/release_preflight.py --env-file .env.staging --staging-transport
   ```

   Questo controllo non approva la release né abilita traffico esterno o provider.
3. **Profilo AI**: il profilo di lancio corrente (`LLM_COST_POLICY=free_only`)
   ammette solo Groq FREE confermato o OpenRouter `:free` con upstream ZDR
   verificato. Eventuale attivazione del profilo AI commerciale a pagamento
   (gateway regionale UE, cap per tenant/globale e kill switch `MELPIS_AI_SPEND_MODE`)
   richiede il completamento del benchmark e del GO #101.
4. **Stripe (solo 3 piani mensili in V1)**: collaudare i flussi in Stripe Test
   Mode (`SANDBOX_ONLY=true`) e Meta sandbox/allowlist (`WHATSAPP_TEST_RECIPIENTS`).
   Per il go-live commerciale (`LAUNCH_PROFILE=commercial_bootstrap`,
   `SANDBOX_ONLY=false`), configurare Stripe Live con i **tre Price ID mensili**
   (`STRIPE_PRICE_STARTER`, `STRIPE_PRICE_PRO`, `STRIPE_PRICE_BUSINESS`),
   `STRIPE_ANNUAL_PRICING_ENABLED=false` e webhook firmato. Verificare prima
   che tutti i trial storici siano protetti lato Stripe contro conversioni automatiche.
5. **Segreti sul VPS**: copiare `.env.production.example` in `.env.production`
   solo sul server (`chmod 640`, owner `root:melpis`), generare una nuova chiave
   Fernet e inserire i segreti. Preparare separatamente `.runtime/supervisor.dsn`
   (`chmod 400`, leggibile solo da UID 1000) con ruolo PostgreSQL a privilegi minimi.
   Non commettere mai segreti.
6. **Preflight release read-only**:

   ```bash
   python3 scripts/release_preflight.py --env-file .env.production
   ```

7. **File runtime legale del frontend** (solo i sei valori legali approvati,
   nessun segreto API/DB, permessi `0600`):

   ```bash
   python3 scripts/write_legal_runtime_env.py --env-file .env.production --output .runtime/legal.env
   ```

8. **Validazione e avvio per digest immutabili**: copiare dal GitHub Actions
   summary `MELPIS_API_IMAGE_REF` e `MELPIS_WEB_IMAGE_REF` (`@sha256:...`).
   Usare `CADDY_SITE_MODE=temporary` + `PUBLIC_HOST` su hostname temporaneo
   finché il DNS finale di `melpis.it`/`app.melpis.it` non punta al VPS; passare
   a `CADDY_SITE_MODE=final` solo dopo verifica DNS autorevole:

   ```bash
   docker compose --env-file .env.production --profile jobs \
     -f compose.production.yml -f compose.inf01.candidate.yml config --quiet
   docker compose --env-file .env.production --profile jobs \
     -f compose.production.yml -f compose.inf01.candidate.yml up -d --remove-orphans
   ```

   Per staging auth-only/transport senza background jobs omettere `--profile jobs`
   e impostare `MELPIS_BACKGROUND_JOBS_ENABLED=false`.

## Go/no-go obbligatorio

- Health `/api/health`, `/api/health/live`, `/api/health/ready` 200 via HTTPS;
  database con TLS `verify-full`, ruoli separati e RLS attiva.
- Registrazione beta controllata, conferma email, login, MFA e isolamento tra
  due organizzazioni distinte (inclusa revoca membership con sessione attiva).
- Webhook Meta firmato: ACK rapido (<500ms), riga inbox durabile, worker
  completato; invio solo a destinatari in allowlist durante sandbox.
- STOP persiste il consenso, blocca invii e produce audit event idempotente.
- Stripe Test: checkout, duplicati, eventi fuori ordine, rinnovo fallito senza
  perdere il periodo già pagato, cancellazione; Stripe Live: chiavi, tre Price
  ID mensili e firma webhook validati con GO separato.
- Fallimento escalation visibile in Inbox e intervento umano disponibile.
- Riavvio API/supervisor durante webhook/retry senza doppio effetto osservabile.
- Prima di dati clienti reali: backup cifrato off-host su Cloudflare R2 UE
  (`scripts/backup_supabase_r2.sh`, senza cancellazione automatica; per snapshot
  C01/v5 usare `scripts/c01_staging_snapshot.py`), monitoraggio esterno alertato
  e restore drill verificato su target isolato (`scripts/restore_supabase_drill.sh`
  + `scripts/verify_supabase_restore_fidelity.py`).

## Rollback

Conservare i due riferimenti digest precedenti (`MELPIS_API_IMAGE_REF` e
`MELPIS_WEB_IMAGE_REF`) e il manifest del commit. In caso di regressione
applicativa compatibile con lo schema:

1. Ripristinare i digest precedenti in `.env.production`.
2. Rieseguire `docker compose --env-file .env.production --profile jobs -f compose.production.yml -f compose.inf01.candidate.yml up -d`.
3. Verificare `/api/health/ready`, `/api/health/live` e stato `supervisor`.

Non usare `docker compose down -v`. Le migrazioni sono additive e non vanno
rimosse nel rollback applicativo; se una migrazione fallisce o emerge drift di
schema/dati, mantenere fermi i writer e ripristinare un backup autenticato
seguendo `docs/operations/c01-staging-cutover-116-122.md` e il replay GDPR v5.

## Evidenze ancora esterne

Codice, manifest e test locali non certificano VPS reale, DNS, consegna email
(quattro recapiti + canale transazionale), consegna Meta, Google Calendar OAuth,
webhook Stripe su endpoint pubblico, backup schedulato o alert esterno ricevuto.
Non segnare queste voci complete prima della Fase B sull'infrastruttura definitiva.
