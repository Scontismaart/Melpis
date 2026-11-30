# C01 staging cutover from SQL115 to SQL122

Prepared 2026-11-30 for [#96](https://github.com/Scontismaart/Melpis/issues/96). Status: **blocked before cutover GO**. See the SQL121 compatibility finding and the Staging metadata check below.

## Target and release

- Target: Staging project ref `ucncxwnhcdrqonknkvau`, region `eu-central-1`, PostgreSQL 17. Supabase management reported `INACTIVE` and refused the catalog-only read transaction. SQL115 and 61 hosted ledger entries are the last independently verified baseline. Current catalog, ledger and drift remain unverified. [SQL115 postflight](https://github.com/Scontismaart/Melpis/issues/91#a06-staging-115-postflight)
- Release: main `00bcbdebefb50010464b94084d59844366acef7a`, tree `35e7461619af6534783695841a3762e68dfce2af`, with [PR #255](https://github.com/Scontismaart/Melpis/pull/255) integrated. The earlier Staging cutovers and their independent recovery and RLS receipts remain historical evidence. [Cutover 060–093](c01-staging-cutover.md) · [Cutover 094–104](https://github.com/Scontismaart/Melpis/issues/96#issuecomment-7032249717)
- The expected baseline coexists with 18 preserved messages, including three billed, and 42 quarantined bookings. Booking review remains due 2026-12-21. Compare the existing authenticated aggregate receipts in private custody if they are needed during the separately approved cutover.
- Accept only the verified Staging ref and matching TLS identity. The repository restore verifier reserves `qfxwqfavnuufdfpkhxtj` as the Production ref. It was identified from source without contacting the project. [Verifier](../../scripts/verify_supabase_restore_fidelity.py)

## Ordered source manifest

The hashes cover raw Git blob bytes from the release above. Export those bytes without Windows newline conversion. Reserve one approved hosted history version per file, after the observed last hosted version, in the private execution manifest. Reject an alias already bound to a different file, a missing predecessor, or any extra migration. Expected ledger after this batch is 68 entries if the verified baseline remains 61. A release containing any additional migration requires a new manifest and GO.

| File in `src/core/db/migrations` | SHA-256 |
| --- | --- |
| `116_ordinary_conversation_booking_retention_plan.sql` | `d263820aed7e33b5416a4a2355623868f3a2b47449d0fd23f78d4fb0eeb17df1` |
| `117_webhook_receipt_minimization.sql` | `4e042f80085e66f56c06d35dcd43cfda7a3dcd76baa79a67f572eb6e6ab1571c` |
| `118_ordinary_linked_booking_replay.sql` | `1de3069d75c0499ebcb7cb2d9b0c0c05e89f47b6c5a7e33c5f5919c90b19cad2` |
| `119_ordinary_booking_dependency_evidence.sql` | `59db3c91ee704a52acbb283c8903b0ae235f1ffd8c129baba5ec8e3756465b2b` |
| `120_global_webhook_receipt_lifecycle.sql` | `494a5de4b1014d1ca094de6eec3d983c671d9b66abef7aeddcc5eaee3376615e` |
| `121_linked_booking_dependency_replay.sql` | `9815902b0d576495aaae20ecb35c11878f19c9f64219d9b5d9d1720161cbb7ed` |
| `122_webhook_replay_proof_review.sql` | `9f6225b74077204fe71646b21864468ddb7f8b03e360f4eb1f8ebd2a207ed1f7` |

## SQL121 compatibility finding

The exact release installs cleanly as the PostgreSQL test administrator. In a disposable PostgreSQL 17.11 upgrade using a real login with the documented Staging owner attributes (`NOSUPERUSER`, `BYPASSRLS`), SQL116–120 apply and SQL121 aborts with `42501` while defining the first function with `SET melpis.booking_dependency_replay=''`. The failing file rolls back. Initializing the custom setting in the session or transaction does not satisfy PostgreSQL's separate authorization check for persisting an unregistered setting on a function. The ordinary migration role cannot grant that permission to itself. [PostgreSQL 17 function configuration](https://www.postgresql.org/docs/17/sql-createfunction.html) · [PostgreSQL validation of custom settings](https://github.com/postgres/postgres/blob/REL_17_STABLE/src/backend/utils/misc/guc.c) · [Supabase hosted role limits](https://supabase.com/docs/guides/database/postgres/roles-superuser)

The stock `public.ecr.aws/supabase/postgres:17.6.1.171` image reproduces `42501` with its platform `postgres` login. An isolated experiment applying a temporary single-parameter grant from the synthetic bootstrap administrator demonstrated the exact boundary. With that diagnostic grant only, the ordered 116–122 upgrade and reapplication under the ordinary owner matched the clean-install schema and ACLs. The diagnostic owner callable function also ran after revoking the grant. This shows where the required permission sits. It does not establish permission or a supported path in managed Staging.

No grant or elevated execution is part of this plan. Before requesting cutover approval, prove a supported way to apply the exact SQL121 with the authorized owner, or obtain a separate decision for a reviewed compatibility correction. A later migration alone cannot fix an abort that occurs before it is reached. Keep every writer fenced if a previously approved maintenance session stopped after SQL117.

## Before requesting execution

1. Verify exact main, post-merge CI and Migration Check and both pinned GHCR OCI indexes, including API/web linux/amd64 and linux/arm64 config revisions. Take the API and worker from the same audited API image. Pair the old runtime with SQL115 and the new runtime with completed SQL122.
2. Reconfirm the Staging ref, trusted endpoint and TLS `verify-full`. In a read-only transaction compare the exact hosted ledger and its approved mappings, PostgreSQL version, extensions, application ownership, grants and defaults, RLS, Auth triggers, constraints and function security. Identify effective owner and runtime roles independently. Review writer inventory, locks and platform jobs. An unavailable catalog, unexpected drift or unknown writer stops preflight.
3. Verify a sufficiently fresh encrypted Staging backup and independent recoverable copy using the approved custody and compare the isolated authenticated restore to the observed baseline. The past restoration validates the method. Record the recovery owner and preserve the authority and inventory needed for GDPR reconciliation. If available copies are stale or recovery fails, stop and obtain separate authorization for a fresh backup or custody action.
4. Agree a maintenance window and verify all webhook ingress, inbox and other writers of the global receipt key can be fenced and drained. SQL117 changes the shape from the raw tuple to a length-framed digest. Old SQL writes fail after 117 and the new writer requires the digest schema. Durable intake may continue only if its independence from the changed path is demonstrated. Otherwise, freeze affected endpoints during the window without acknowledging work that was not durably accepted. Pause Calendar, Stripe, retention, scheduler and other workers that could observe an intermediate state. Recheck leases, in-flight transactions and quiescence before applying.
5. Qualify the existing per-file atomic runner against the exact manifest and the observed target owner/ledger. Validate read-only dry-run behavior in isolation. Keep the existing reviewed timeouts and their scope inside each transaction. Record the planned aliases, runner and artifact digests in the GO package. No roles bootstrap, seed, history repair, provider activity, retention enablement or cohort changes are part of this batch.

## Execution after a separate GO

1. Use a single operator and the verified TLS target. Record initial history and catalog receipts and hold incompatible writers quiescent. For each file apply the exact blob with its ledger record atomically, in listed order, using the approved owner. Read back that file's history and schema checkpoint before continuing.
2. Check SQL116 ordinary retention planner boundaries. After SQL117 check receipt cardinality, uniqueness, digest type and original receipt-time preservation. Confirm the obsolete raw tuple columns are absent. Check the linked planner and fences in 118, private dependency evidence in 119, verified receipt conclusion in 120, authenticated replay authority in 121 and explicit proof review in 122. Review the digest-only service-role ACL, the owner-only proof and recovery functions, and the ordinary retention flags. Verify that SQL117/120 did not backfill a verified conclusion from receipt creation time. Do not run lifecycle mutations during the cutover.
3. Compare catalog, effective ACLs, valid indexes and constraints, scope and Auth triggers with the approved baseline plus exact deltas. Check aggregate accounting, quotes and cohort integrity using the existing private evidence procedure under the separate GO. Check that the candidate API and worker agree on schema and receipt identity. Preserve all provider and retention execution gates. Resume only the compatible processes explicitly authorized for the maintenance window.
4. Stop on a statement failure, timeout, uncertain commit, unexpected history, integrity drift, broadened grant, incompatible image or active old writer. Keep writers fenced. Read ledger and catalog to establish the last confirmed commit. Rehearse any corrective forward change and obtain a separate GO. If a controlled reconstruction is required, use the authenticated backup and independent v5 reconciliation in an authorized isolated target. Do not re-open traffic until ACLs, Auth and the GDPR replay state agree. [Recovery procedure](c01-staging-cutover.md#free-tier-reconstruction)

## Local rehearsal and access evidence

- Clean install applied the 119 catalogued files through SQL122 on disposable PostgreSQL 17.11. The stock-owner rehearsal isolates the SQL121 block. In the separate experiment, the normalized schema and ACL digest matched clean install, upgrade and reapplication: `8e84ebbf7f2a92e0e68bcddf5b1be65286036586950ef98dea9462c00033a6d2`. Two synthetic tenant quota records, legacy webhook receipt identities and timestamps, effective role permissions, indexes and constraints passed. These database results apply to the exact release tree.
- The targeted API/worker suite on disposable PG17 and Valkey passed 205 tests. It covered beta roster, registration and callback, membership revocation, MFA/GDPR authorization, Stripe entitlement validation with simulated events, quota and worker private-role restrictions, and tenant isolation. Ten opt-in tests skipped in that invocation. The earlier independent encrypted-restore evidence remains linked in the [A06 acceptance record](a06-acceptance-evidence.md).
- Runtime readiness must still be certified from the actual future API pool and worker process, including project/TLS, session/effective role and ACLs. The hosted catalog role does not establish the runtime principal. Keep the original two-tenant checks, email signup/confirmation, membership revocation with an existing session, privileged access and entitlement restrictions in supervised scope. [Dedicated worker role](private-booking-worker-identity.md)

## PDF/RAG compatibility

| Plan | Total, decimal | Per file, decimal | Current compatibility |
| --- | ---: | ---: | --- |
| Essenziale | 100 MB | 10 MB | 10,000,000 bytes fits the current per-file technical ceiling |
| Crescita | 1 GB | 25 MB | 25,000,000 bytes exceeds the current limit |
| Scala | 5 GB | 50 MB | 50,000,000 bytes exceeds the current limit |

On this release the commercial and trial byte quota fields remain unset. Upload admission fails closed until configured. SQL066 caps both published and pending byte evidence at 20,971,520 bytes. The application upload ceiling is also 20,971,520 bytes. Nginx's `21m` is a request-body cap with multipart overhead and does not override the app or SQL limits. Supporting 25 and 50 MB requires the SQL066 follow-up in #96 and coordinated application and Nginx changes after #97 capacity evidence and separate GO. End-to-end verification of configured per-file and total limits remains required in #101. No change to trial or activation of commercial quotas is included here. [SQL066](../../src/core/db/migrations/066_document_file_bytes.sql) · [Application limits](../../src/core/documenti/limits.py) · [Nginx](../../web/nginx.conf)

## Cost and release gates

The plan uses the existing Staging and already approved recovery arrangements, with zero new spend. Stop and reassess if reactivation or an unavailable backup would require new spend or a custody change. Keep #96 open until SQL121 compatibility, the live baseline, cutover, deployed principal and original access checks are certified or explicitly separated. Any proposal to separate deployed validation must retain original real-tenant access, membership revocation, limited registration and service-role authorization requirements. All existing #91, #100 and #121 gates remain in force, including A3 authenticated retirement and the separate #100 disposition before any extended retention activation. The #97 storage, backup and journal prerequisites and the integrated #101 beta gate remain mandatory. The exact hosted history aliases are a prerequisite for a future cutover GO.
