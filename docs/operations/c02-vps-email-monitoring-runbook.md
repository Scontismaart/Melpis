# C02 Operational Runbook — VPS, Email Channels, Monitoring & Incident Response

**Scope:** Issue [#97](https://github.com/Scontismaart/Melpis/issues/97) (Phase B execution after founder GO and domain/VPS purchase).
**Companion docs:** `docs/DEPLOY.md`, `docs/operations/oracle_vm_bootstrap.md`, `docs/operations/inf01-shared-embedding.md`, `docs/operations/supabase_r2_backup_restore.md`, `docs/operations/c01-staging-cutover-116-122.md`.

## 1. Two-Channel Email Setup (DNS, SPF, DKIM, DMARC)

Melpis uses two deliberately separated email channels so operational/legal correspondence never shares sending reputation or credentials with automated app/Auth emails.

### Channel A — Corporate mailboxes on `melpis.it`
- Addresses required by C05: `info@melpis.it`, `support@melpis.it`, `privacy@melpis.it`, `amministrazione@melpis.it`.
- Preferred low-cost pattern: registrar-included IMAP mailboxes on `melpis.it` (e.g., 5 mailboxes bundled with domain renewal ~€16.49/yr net).
- Verification before closing #97:
  1. Inventory existing DNS records first; configure MX, single SPF record per hostname, DKIM, and DMARC (`p=none` initially for observation, then `p=quarantine`/`p=reject`).
  2. Test both **inbound receive** and **authorized outbound reply** (verifying SPF/DKIM/DMARC `PASS` in message headers) from all four addresses.

### Channel B — Transactional emails on dedicated subdomain (e.g., `mail.melpis.it`)
- Provider candidate: Resend Free (up to 100/day, 3,000/month) or equivalent EU-compatible SMTP provider after verifying DPA/terms.
- Configure DNS on the transactional subdomain (`SPF`, `DKIM`, `DMARC`, return-path) and disable link/open click tracking.
- Issue **separate API/SMTP credentials** where supported for:
  1. **Supabase Auth custom SMTP** (signup confirmation, password reset, invite emails) — verify Auth rate limits.
  2. **Melpis application SMTP** (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`) for HITL escalation alerts and suspension notices.
- Verification: send and receive a real signup confirmation, password reset, team invite, and HITL escalation test email to an operator mailbox; confirm headers pass SPF/DKIM/DMARC and contain zero leaked tokens in app logs.

## 2. External Monitoring & Alerting (No Self-Hosted Telemetry Stack)

Use one free external uptime monitor (e.g., Better Stack / UptimeRobot free tier) delivering alerts to an **external email address outside `melpis.it`** so alerts arrive even if the VPS or `melpis.it` DNS fails. Never place credentials or customer identifiers in probe URLs or payloads.

| Probe / Signal | Target / Mechanism | Alert Condition |
|---|---|---|
| HTTPS Liveness | `GET https://melpis.it/api/health/live` | Non-200 (also catches >300s stalled worker loops in Compose runtime) |
| HTTPS Readiness | `GET https://melpis.it/api/health/ready` | Non-200 (DB/pool failure) |
| AI Config Check | `GET https://melpis.it/api/health/ai` | Non-200 (local AI config/policy mismatch; makes no LLM call) |
| Daily Backup Heartbeat | Cron exit + heartbeat ping from `/usr/local/sbin/melpis-backup` | Non-zero exit or >26 hours since last verified R2 upload |
| Host Disk & Container Health | Daily host check / cron alert (`df -h`, `docker compose ps`) | Disk >80% or `supervisor` / `embedding` / `valkey` unhealthy |
| Error Tracking | Sentry Free (`SENTRY_DSN`, PII scrubbing enabled) | New unhandled exception or persistent provider failure |

Verification before closing #97: trigger one controlled alert (e.g., temporary probe failure or test Sentry event) and confirm actual delivery and recovery notice on the external mailbox.

## 3. Incident Response, Emergency Stop & Rollback

### Severity levels & immediate containment
- **SEV-1 (Data/Tenant/Auth/Billing integrity, runaway AI spend, or GDPR incident):**
  1. **Immediate global AI kill switch** (stops all new LLM dispatches while keeping Dashboard/Inbox & A03 recovery online): set `MELPIS_AI_SPEND_MODE=stop` in `.env.production` and restart `api` (`docker compose --env-file .env.production --profile jobs -f compose.production.yml -f compose.inf01.candidate.yml up -d api`).
  2. **Per-tenant AI pause** (isolates one tenant while keeping Inbox/manual replies open): set `organizations.ai_accounting_blocked = TRUE` for that exact `organization_id` (see `docs/operations/d02-beta-onboarding-kit.md`).
  3. **User/session emergency revocation**: set `auth_access_lifecycle.disabled_at = NOW()` (`docs/phase8-closed-beta-gate.md`).
  4. **Full ingress stop** (if schema/data integrity is at risk): stop `api` and `supervisor` while preserving volumes (`docker compose stop api supervisor`). Never run `docker compose down -v`.
- **SEV-2 (VPS downtime, stuck worker, provider outage):**
  1. Check `docker compose ps`, `docker compose logs --tail=100 api supervisor caddy valkey`, and `df -h`.
  2. Confirm whether `/api/health/live` reports a stale loop (`inbox_task`, `inbound_task`, `retry_task`, `governance_task`) or `supervisor` missed `/tmp/reap.ok`.
  3. Do not blindly restart before capturing sanitized logs and checking `sending_ambiguous` / `provider_attempt_runtime` rows.
  4. Restart only the affected service; verify idempotency (zero duplicate outbound messages or bookings).

### Application Rollback (Immutable Digest)
1. Retrieve the previously verified `MELPIS_API_IMAGE_REF` and `MELPIS_WEB_IMAGE_REF` (`@sha256:...`) and matching env backup.
2. Verify schema compatibility (all V1 migrations are additive; never drop tables or roll back committed additive migrations as part of an image rollback).
3. Restore the two digest variables and run:
   ```bash
   docker compose --env-file .env.production --profile jobs \
     -f compose.production.yml -f compose.inf01.candidate.yml up -d --remove-orphans
   ```
4. Verify `GET /api/health/live`, `GET /api/health/ready`, `supervisor` health, and inbox draining.
5. If a migration or data corruption requires database recovery, keep writers fenced and execute an isolated restore from the verified R2 encrypted archive + v5 GDPR journal replay before reopening traffic (`docs/operations/c01-staging-cutover-116-122.md`).
