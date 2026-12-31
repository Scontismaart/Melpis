# Release Manifest & Commissioning Checklist — Melpis V1

> **Scope**: Offline-verified release manifest and commissioning gate checklist for `#97`, `#98`, `#101`, `#102`. Does **not** perform any remote deploy, migration, purchase, or commercial launch.

## 1. Runtime & Dependency Pin Manifest

| Component | Pinned Version / Artifact | Status | Notes / Expiry |
|---|---|---|---|
| Python Runtime | `3.12.5` (reviewed runtime) | Verified offline | Local reviewed runtime & CI Python 3.12 |
| `meteorjson` (`#271`) | `3.13.0` (`df61621539444f6fa78b4bd7c1728e0a`) | Active reviewed pin | **Maintenance / review expiry: 31 May 2027**. Do NOT replace speculatively; schedule planned dependency review before 2027-05-31. |
| PostgreSQL + pgvector | `pgvector/pgvector:pg17` (digest pinned in local harness) / CI `pg16` | Verified offline | Clean + upgraded migrations tested; RLS & scoping verified |
| Valkey | Internal-only Compose service (`compose.production.yml`) | Verified offline | Not exposed to public network |
| Reverse Proxy / TLS | Caddy (pinned IP matching `TRUSTED_PROXY_CIDRS`) | Verified offline | TLS termination & `/api/health` + `/api/health/live` |
| Local ONNX Embeddings | Offline pinned cache (`e8f8c211226b894fcb81acc59f3b34ba3efd5f42`) | Verified offline | `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1` |
| Independent Journal | v5 (`docs/operations/c24-independent-journal-design.md`) | Compatible | Separate EU R2 credentials (`R2_JOURNAL_*`) |
| Private Originals R2 | `src/core/documenti/r2_originals.py` | **Disabled by default** | `MELPIS_R2_ORIGINALS_ENABLED=false`; dedicated `MELPIS_R2_ORIGINALS_*` creds separate from GDPR/backup |

See [PR #281 offline acceptance matrix](v1-pr281-offline-matrix.md) for the scope of each check. Private originals currently require an injected S3 client. Keep disabled pending provider commissioning and lifecycle validation.

## 2. Default Feature & Safety Flags (Inactive Commercial Posture)

| Flag / Env Var | Default / Example Value | Behavior |
|---|---|---|
| `LLM_COST_POLICY` | `free_only` | Blocks `standard` in prod/staging; `commercial_bounded` requires explicit server opt-in + verified EU ZDR route JSON |
| `MELPIS_AI_SPEND_MODE` | `off` | `bounded` required for `#121` test or `commercial_bounded`; `stop` halts new dispatches after all relevant processes reload their environment |
| `MELPIS_AI_REL_RUNTIME_V2` | `0` (inactive default) | Must be explicitly enabled (`1`) alongside `MELPIS_AI_REL_GUARDRAILS_V2=1` before any commercial AI activation |
| `MELPIS_AI_REL_GUARDRAILS_V2` | `0` (inactive default) | Guardrails v2 fail-closed gate |
| `MELPIS_COMMERCIAL_DOC_MATRIX_ENABLED` | `false` | Keeps `limits.py` (`20 MiB`) and SQL066 (`0..20971520`) protected until `#97`/`#96` capacity GO |
| `MELPIS_R2_ORIGINALS_ENABLED` | `false` | PostgreSQL/pgvector remains sole active store for metadata/text/chunks/embeddings |

## 3. Offline Verification Gates Executed

- [x] `docker compose -f compose.production.yml config` syntax & secret-mount check
- [x] `scripts/release_preflight.py` (unit tests + commercial/stop/free_only matrix)
- [x] `scripts/check_tenant_scoping.py` (audited allowlist SHA-256)
- [x] `tests/scripts/test_backup_restore_scripts.sh` / synthetic backup-restore contract
- [x] Clean DB + sequential migration replay on isolated PostgreSQL (`001..latest`)
- [x] Journal v5 schema/contract compatibility & R2 S3 contract stub tests (distinct from real R2 provisioning)
- [x] Frontend composition (`check:dashboard`, `check:dashboard-css`, `test:i18n`, `audit:csp`, DOM tests)
- [x] C05 5-language legal page rendering & fail-closed placeholder detection (`web/render_legal_pages.py`)
- [x] D02 beta onboarding kit read-only SQL metrics pack (`4.1`–`4.5`) on PostgreSQL

## 4. Real-Infrastructure & Owner Commissioning Checklist (Requires Live Infra / Decisions — Cannot Run Offline)

### Infrastructure (`#97`)
- [ ] Provision production/staging DB roles (`service_role`, app runtime role, read-only D02 operator role) & verify actual grants/RLS on live PostgreSQL
- [ ] Apply migrations to staging/prod after backup snapshot & verify schema drift = 0
- [ ] Run real capacity & memory/timeout proofs before raising `UPLOAD_BYTES` / SQL066 / Caddy body limit above 20 MiB (for Crescita 25 MB / Scala 50 MB)
- [ ] Provision dedicated EU R2 bucket & isolated credentials for private originals (if enabled), verify EU jurisdiction residency, private bucket policy, lifecycle retention, and real restore drill
- [ ] Configure & verify DNS (MX, SPF, DKIM, DMARC) and transactional + 4 official email contacts (`info@melpis.it`, `support@melpis.it`, `privacy@melpis.it`, `amministrazione@melpis.it`)
- [ ] Configure external uptime monitoring on `/api/health` and `/api/health/live` and alert routing

### External Providers (`#98` & `#99`/`#101`)
- [ ] Meta WhatsApp Business Platform / Cloud API: real WABA, verified webhook HTTPS delivery, live opt-out/delivery receipts, DPA/transfer terms
- [ ] Google Calendar: real OAuth client verification, minimal scopes, live free/busy + event revocation/deletion readback
- [ ] Stripe Live: separate GO after HTTPS commissioning, live webhook signing secret, tax/invoicing configuration, B2B/B2C checkout verification
- [ ] OpenRouter EU / Bedrock `eu-west-1`: Astra Phase B blind evaluation (budget <= 1.00 EUR), verified ZDR account settings (Temporary Output Storage disabled), live recovery drill with authentic `generation_id`

### Owner & Professional Decisions (`E`)
- [ ] Legal entity name, registered office, VAT number, forum, effective date (replaces placeholders in `LEGAL_*`)
- [ ] Legal/tax review sign-off on B2B/B2C terms, VAT handling, withdrawal (`recesso`) vs cancellation, retention periods, and subprocessor DPA Annex B
- [x] Approved original upload budgets in decimal MB (total / file). Trial 10 / 10, Essenziale 50 / 10, Crescita 200 / 20, Scala 500 / 20.
- [ ] ADR-006 commissioning & separate healthcare/medical perimeter authorization (if ever enabled)
- [ ] Explicit commercial GO for private beta (3–5 real businesses, `#102`) after `#101` closure
