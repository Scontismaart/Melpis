# A06 GDPR rights operations runbook

> **Staging baseline status (2026-12-16):** Staging (`ucncxwnhcdrqonknkvau`) is
> currently aligned through **SQL115** (61 migration entries). References below
> to "Staging migration 104 baseline" or "candidate SQL106/109/113/114/115"
> reflect historical dated milestones preserved for auditability. Pending
> cutover is strictly **SQL116–SQL122** (`docs/operations/c01-staging-cutover-116-122.md`).

## Meta receipt expiry and restore

This procedure requires the coordinated SQL122 cutover and the reviewed API
and workers on every instance (#97). Keep legacy writers drained. Do not mix
ordinary expiry with an old reader or extended-proof transition job. The
application has no automatic permission to run owner maintenance.

1. Monitor `meta_manual_review_required` by tenant, channel, trace and event
   time. Review the original in the authorized Meta inbox, including data
   rights requests. Do not copy the content to logs. Signed WhatsApp seconds
   and Instagram milliseconds are checked per event at intake and processing.
   The automation window is 24 hours with at most 300 seconds of future skew.
   Missing or unusable times never authorize ordinary processing. Preserve
   STOP, including interactive replies. Verify template approvals directly
   before enabling sends. A callback alone can only restrict template use.
2. With the existing lifecycle owner and current independent v5 authority,
   call `src.core.gdpr.webhook_expiry.expire_ordinary_webhook_receipts`
   on a dedicated connection for one organization with its current inventory
   bytes, pinned SHA-256, verification and encryption keys via the existing
   protected runtime. Preview by default. A missing tenant pin, stale inventory
   or unavailable authority blocks the batch. Resolve overdue proof reviews
   explicitly. Do not create an extension as a workaround for missing lineage.
3. Only during authorized operation, use `GDPR_RETENTION_EXECUTION_ENABLED=true`
   with `GDPR_WEBHOOK_REPLAY_PROOF_TRANSITION_ENABLED` off and `apply=True`.
   Process at most 500 per call until zero. Record aggregate counts, errors
   and policy reference per run. Schedule through the owner maintenance
   process, monitor overdue eligible work and keep exceptions under review.
   No timer is activated by this change. A successful batch covers only
   concluded ordinary receipts. Preserve pending signed proofs, extended
   digests, holds, ambiguous legacy rows and separate accounting. Inbox
   payload scrubbing, event keys and worker lineage remain separate. A
   receipt count is never evidence that every copy has expired.
4. On restore, keep traffic and side effects off. Reconcile policy, holds,
   suppression, dispositions and erasures against current independent pins.
   Reapply due expiry in isolation. Establish the last possible pre-restore
   effect time including writer drain and clock uncertainty. If unknown,
   keep affected processing off. Set `MELPIS_META_RESUME_AFTER` to that UTC
   epoch second on all API and worker instances. Include the whole second.
   The fragment filter adds 300 seconds for allowed provider skew. Hold new
   traffic until this interval passes or manually review that interval.
   Do not remove the boundary while any pre-boundary jobs could be claimed.
5. Before reopening, review the gap since the snapshot and all pending,
   leased and ambiguous work including AI, confirmations, delivery attempts,
   provider operations and opt-outs. Reconcile against independent receipts
   or use human review. Keep uncertain actions stopped. A newly signed event
   with altered time can pass a freshness check. Existing message IDs and
   domain idempotency remain necessary. Verify channel behavior in #98.
   The restore verifier alone never authorizes traffic.

### Historical staging bookings

Run `scripts/a06_review_test_cohort.sql` read-only under the SQL115 owner
for aggregate triage. The result is not a deletion permit. Compare the exact
tenant/booking pairs with the independently held review. Check indirect
copies, current provider references, ownership, holds, policy and actual
FKs/triggers. SQL115 release makes surviving booking audit entries visible
again. Do not release first. Before any cleanup, retain an authenticated
external disposition and require older recoverable copies, including those
predating SQL115, to stay isolated until the same exclusion has been proved.
Require an atomic release and removal with controls for unrelated rows and
accounting. A reviewed release leaves the immutable minimum registry intact.
No cleanup, remote migration or retirement of backup copies is run here.

## Status and authority

A06 is a technical partial, not issue closure or a legal certification. The
DPA remains an unpublished contractual draft. The founder has approved the
five product decisions in [Privacy V1.0](../governance/privacy-data-governance-v1.0.md),
registered as `melpis-privacy-v1.0`; those decisions are closed, not pending
preference choices. This is not proof of effective enforcement. Migration 063 seeds no policies;
policy and operation-event records are immutable, and the application
`service_role` cannot insert, update, or delete policy rows. A controller or
authorized administrator must establish compatible effective tenant instructions,
versioned records and an authorized operational cutover
before primary-data erasure or retention can run. Do not infer periods from
legacy constants or sample values. The product registry now checks supported
worker day schedules against the approved maxima, including the locked latest
row and cross-category C2.4 permission. Unsupported schedules fail closed;
they are never silently clamped. The ordinary inbox and dashboard have 60-day
message visibility controls. Complete expiry coverage and full
last-pertinent-activity timing still require implementation and verification;
see the [category matrix](../governance/privacy-v1-implementation-matrix.md).

All three execution flags default to off and must be set explicitly to the
literal string `true` for their separate work:

- `GDPR_ERASURE_EXECUTION_ENABLED`
- `GDPR_RETENTION_EXECUTION_ENABLED`
- `GDPR_PROVIDER_ERASURE_EXECUTION_ENABLED`

The cursor-backed C2.4 retention and hotel lifecycle sweep is a separate
least-privilege worker. It is scheduled only when all three of these are
`true`: `GDPR_RETENTION_EXECUTION_ENABLED`,
`GDPR_C24_OWNER_RETENTION_ENABLED`, and `GDPR_C24_AUTO_RETENTION_ENABLED`.
It also requires `GDPR_C24_OWNER_RETENTION_DSN`, a dedicated connection whose
login is validated for the narrow `melpis_c24_retention` role. The optional
`GDPR_C24_RETENTION_INTERVAL_SECONDS` must be between 60 and 86,400 seconds
(default 3,600). The scheduler fails closed if the dedicated DSN is missing;
it never falls back to the application/service-role connection. These code
gates do not establish that a deployed schedule, role, DSN, or policy exists.

No production policy rows or operational approval are documented here. Until
those approvals and deployment checks exist, erase requests should remain
blocked and retention should not mutate primary data. Export snapshot expiry
is separate from primary-data retention.

## Endpoints and authorization

Export and erasure request routes, plus operation status/retry, require an
authenticated organization owner with current MFA (`aal2`). Informational
routes such as the DPA and retention-policy response are not owner request
routes. Export initiation requires a current authenticated session. Download
also requires the same owner, account, user, organization membership, and
authenticated session that created the ticket. Stale or missing session
identity is rejected. When an owner belongs to multiple organizations, the
selected organization must match the export's organization.

| Method and path | Purpose |
| --- | --- |
| `GET /api/gdpr/export` | Legacy organization export request. Creates a bounded snapshot and a one-time download ticket. |
| `POST /api/gdpr/export` | Scoped export. JSON body: `request_id` (UUID, required), `scope` (`organization`, `contact`, or `account`, default `organization`), and `subject_id` (UUID; required for `contact`). |
| `GET /api/gdpr/download` | Streams the ticket's snapshot once after rechecking owner, MFA, organization, session and current membership. |
| `POST /api/gdpr/download/revoke` | Revokes the current ticket and its snapshot where present. |
| `POST /api/gdpr/delete` | Durable erasure request; JSON body required with `request_id` (UUID), `scope`, and optional `subject_id`. Returns HTTP 202 with operation status. Missing body is rejected; do not create non-idempotent requests implicitly. |
| `GET /api/gdpr/operations/{operation_id}` | Reads the requester's operation status and step summary. |
| `POST /api/gdpr/operations/{operation_id}/retry` | Re-evaluates a durable erasure operation; it does not make an uncertain provider deletion safe to repeat. |

`request_id` is idempotent per organization and requester. Reusing it with a
different kind, scope, or subject returns conflict. A contact identifier is
looked up within the selected organization. Account scope refers to the
requesting authenticated account for export; shared authentication-account
erasure remains blocked for owner-transfer and identity-provider review.
Erasure is currently supported for organization and contact scopes subject
to policy and cutover gates.

For a blocked account-scope erasure, the controller can call
`review_account_erasure` with the exact persisted organization, operation
and requester UUIDs from a read-only owner transaction at repeatable-read
isolation. It reports fixed blocker codes for the current observed account
profile, membership, ownership, assignment, invitation and audit dependencies.
It never discloses foreign tenant identities or grants execution authority.
Independently authorized global account disposition, provider identity and
receipt verification, and session revocation and backup/replay arrangements
remain required even when no additional local dependency is observed.

For an approved organization-scope erasure, the tenant links authorizing
access are revoked and its pending invitations removed in the same committed
local stage. Candidate SQL114 prevents new membership grants for an erased
organization and blocks visibility of stale legacy grants. It does not
delete a global Auth identity, disable sessions for other organizations or
transfer another tenant's ownership. If a pre-SQL114 committed erasure still
has tenant access links, reconciliation requires the exact persisted case,
current policy, no applicable active hold and the authorized execution
cutover. A quarantined restore must reconcile those links before acceptance.
The original requester receives the immediate local partial outcome, and
subsequent review of a revoked tenant is performed by a separately
authorized operator against the exact persisted operation. Ordinary tenant
access remains revoked.

Candidate SQL113 discloses only verified completion and inbound receipt
summaries through the existing encrypted organization or contact snapshot.
The backend function checks the running export, exact requester, organization
and current joined owner membership, including the active Auth lifecycle.
The existing API supplies owner and MFA authorization, and download access
remains independently rechecked. The function exposes neither raw private
tables nor provider payloads, and unknown historical relations are excluded.

The download ticket is a short-lived, HttpOnly, Secure-when-configured,
SameSite=Strict cookie with a 15-minute lifetime. Redis and the export
encryption key are required. There is no bearer download URL; the response
returns only the same-origin `/api/gdpr/download` path. Cache and referrer
headers prohibit storage and referrer leakage. Legacy inline tokens that do
not point to a durable encrypted snapshot are rejected with 404 and no inline
data is returned. Do not copy tickets into logs, support systems, or URLs.

Snapshots are encrypted in PostgreSQL and streamed in bounded chunks. A row
over 512 KiB is omitted and recorded as partial. A snapshot over 512 MiB fails
closed and requires a controlled offline export process. Access to a snapshot
expires after 15 minutes. The dedicated `gdpr_export_expiry` job runs every
minute when the scheduler is active, independently of the primary-data flags
and worker-capability scrubbing. It removes encrypted chunks and marks each
operation expired in the same transaction. It skips locked operations, works
in batches of 100 with a maximum of ten batches per run, and reports
`oldest_overdue_seconds` without subject or tenant identifiers. Monitor failed
runs and overdue age, including across restarts and periods of high export
volume. Physical removal depends on the deployed schedule and its capacity.
Streaming reads one authorized chunk at a time without holding a database
lock while the client receives it. Revocation and expiry stop later chunk reads.
The export manifest identifies excluded and partial categories. External
copies and backups require separate coverage evidence.

## Handling an erasure request

1. Confirm the owner and organization through the application, and record the
   supplied request ID and operation ID in the approved support workflow. Do
   not place contact text or credentials in operator notes.
2. Drain inbound webhook processing, AI generation, outbound delivery, and
   booking work for the organization. Resolve every uncertain provider attempt
   and quota reservation; an unresolved attempt blocks local erasure. Active
   bookings require controller action. Do not infer safety from an elapsed
   worker lease.
3. Review the operation status and blockers. The current implementation
   requires valid, unexpired, non-held, erasure-enabled policies for the
   categories involved and the cutover. Organization scope also requires
   knowledge-content and organization-profile policies. Missing policy rows
   are expected until C05 approval is recorded through the authorized process.
   With migration 107, local erasure also checks scoped holds under the tenant
   lock that serializes hold and policy changes. A known overlap yields
   `scoped_legal_hold`. Unresolved record lineage or a potentially shared inbox
   or worker-cache copy yields `legal_hold_scope_unverified`. An overdue review
   remains a hold until the authorized release is recorded. When a hold registry
   exists but the restricted lookup is unavailable, erasure is deferred with
   `legal_hold_check_unavailable`. The backend receives only a decision for
   the persisted operation. It does not read hold reasons or review identities.
4. If the checks pass and erasure execution has been approved and enabled,
   the local transaction creates a durable erasure barrier and erases or
   redacts the supported relational records. It does not physically cascade
   delete the organization. Billing, audit, provider accounting, backups, and
   shared authentication accounts remain separately governed.
5. Contact-scope processing uses verified relational contact links. Unknown
   subject relationships in documents, chunks, FAQ/cache material, and
   unstructured text require controller review; the result remains partial or
   held. Free-text content may contain other people. Do not mark it erased by
   inference.
6. External provider work is a separately fenced stage. Recorded dependencies
   can include Meta, AI providers, Google Calendar and Business, Airtable,
   external booking, configured Softr/Sentry/SMTP, Stripe retention review,
   backups, and worker caches. Dispatch claims only an existing inventoried
   step after the locked erasure operation has confirmed local work and remains
   partial. `provider.inventory_review` is reserved for the controller. A
   lookup at a provider is allowed only for an authorized uncertain step. Only a verified,
   authenticated, operation-correlated deletion receipt confirms a stage.
   Bare HTTP 2xx/202 and transport failures are uncertain. Never resend a
   destructive request after uncertainty without provider-native idempotency
   and trusted reconciliation. Provider execution is disabled unless separately
   authorized. Existing Airtable/Softr propagation helpers make no HTTP
   requests and return unconfirmed results. Discovering configuration is only
   evidence of possible copies, not proof that historical copies are absent.
   A stage rejected locally before dispatch exhausts its automatic budget after
   five attempts and records `provider.dead_letter`. The operation stays
   partial. An authorized operator can record an opaque remediation reference
   to allow one additional attempt. This route does not reopen uncertain stages
   and makes no HTTP request itself.
7. Report the durable status and each blocker or partial category to the
   controller. Do not report complete while any required provider receipt,
   worker-cache handling, backup treatment, legal decision, or review remains
   unresolved.

## Review of partial subject exports

The frozen subject export intentionally excludes unstructured content when a
reliable subject boundary cannot be proven. The following is a proposed
operator procedure, not an enabled application feature or evidence that a
manual review has occurred. Until the controller adopts the workflow and names
an authorized reviewer and secure delivery route, keep the export marked
partial or held.

1. Authenticate the requester through the owner-and-MFA route and verify the
   requested subject belongs to the requested organization. Use the export
   operation ID and manifest as the scope record; never search by a contact
   string across tenants.
2. List the excluded/partial categories from the manifest. Identify only the
   specific records whose relationship can be reviewed without expanding the
   organization scope. Do not query arbitrary tables or change the frozen
   export snapshot in place.
3. Assign a reviewer authorized by the controller and restricted to the
   necessary tenant and categories. Review only the excluded material needed
   to answer the request. Redact other people's identifiers, credentials,
   unrelated special-category data, and content outside the request scope.
4. If the subject cannot be separated reliably, the record has unknown
   lineage, or a hold/third-party right may apply, stop and refer it to the
   controller or qualified reviewer. Leave that category partial/held; do not
   infer ownership or erase the source to make the export appear complete.
5. If the controller authorizes a supplementary extract, store it through the
   approved encrypted case-delivery channel. Record only the operation ID,
   category, reviewer, review date, redaction decision, disposition, and a
   non-sensitive artifact reference/hash. Keep source text and tokens out of
   issue comments, CI output, and ordinary logs.
6. Deliver the original manifest and the separately identified supplement
   together. Do not mark the application operation complete by ad hoc SQL.
   Resolve the status only through a verified workflow that records every
   requested category and outstanding provider/backup step; otherwise the
   result remains partial.

The barrier prevents later guarded data production for an erased contact or
organization. It is durable and is not cleared by a timeout. Before allowing
traffic to resume after an erasure event, verify all relevant writers honor
the database barrier and that blocked inbound data is handled according to
the controller's instructions.

## Retention, backups, and evidence

Primary-data retention runs only when `GDPR_RETENTION_EXECUTION_ENABLED=true`
and valid, approved per-tenant category policies exist. The general daily job
returns before its ordinary content worker when the newer C2.4 schema is
present, and removes only typed C2.4 booking proposal fields from eligible
source/cache records. SQL096 adds a bounded, hold-aware purge for eligible
terminal C2.4 messages only when receipt and subject lineage are present,
along with the policy and lifecycle checks; `deleted_at` need not be set. It
is in the Staging migration 104 baseline recorded on issue #91. No live
schedule is proven. Ordinary or legacy messages
without those C2.4 fields have no verified 90-day cleanup path in this
snapshot; overall message-retention coverage remains open.
The product policy does not assign a simulator-response period or authorize a
general simulator-response purge. The general job also does not perform the
dedicated C2.4 lifecycle sweep; SQL096 replaces and extends the SQL089
`c24_retention_sweep()` path. SQL098 keeps a fixed due-date horizon for each
scan of inbox envelopes, messages, conversation state and concluded request
receipts. A batch considers up to 100 targets. Work that becomes due after the
scan started can enter the next scan when the cursor wraps. The target routines
still check the current tenant policy, holds, lineage and activity on each
attempt. Ordinary and hotel sweeps each commit their own transaction and
cursor. Each transaction revalidates the dedicated operator. If an ordinary
sweep hits a transient lock or timeout error, hotel work can still commit and
the scheduler reports a failed run. Authorization failures stop the run.
`GET /api/gdpr/retention-policy` reports
`policy_version=tenant-approval-required`, the `C05 #100` policy/cutover gate,
and `null` for `retention_days`, `purge_after_days`, and
`simulator_response_days`. `simulator_history_idle_hours=24` is not a legal
retention period. `automatic_erasure_enabled` reflects the execution flag and
does not by itself establish policy approval.

| Category or copy | Code path and policy source | Failure, holds, and what is not proven |
|---|---|---|
| `messages_content` | With the newer C2.4 schema present, the generic job exits before its ordinary content worker. SQL096 adds a bounded hold-aware purge for eligible terminal C2.4 messages that have verified `c24_received_at` and original-subject lineage; `deleted_at` need not be set. SQL096 replaces and extends the SQL089 `c24_retention_sweep()` path, which handles supported lifecycle-aware inbox/source content under the dedicated role. | No mutation without the global flag and current tenant policy. C2.4 honors tenant `legal_hold`, `erasure_allowed`, valid policy windows, and lifecycle fences. Ordinary/legacy messages without C2.4 lineage have no verified 60/90-day cleanup path in this snapshot. A C2.4 database error stops that sweep; logs omit driver detail. Remote application is unverified; no live schedule or deployed tenant record was verified. |
| `simulator_responses` | No general retention path is authorized by the product policy; `simulator_response_days` is null. C2.4 booking proposal fields have a separate typed removal path. | A 24-hour simulator-history setting is not a legal retention period. Local simulator cache is a separate copy; no approved period or deployed purge schedule is proven. |
| `booking_conversation_content` | Migration 089 and the C2.4 owner sweep expire eligible typed conversation state/proposal material under the approved category policy. | The allowed effective period comes from a valid tenant record within the approved product policy. Legal hold, erasure permission, source lineage, and fences are checked. This is not blanket deletion of all booking text or customer records. |
| `technical_receipts` request records | The SQL089 sweep, replaced and extended by SQL096, handles concluded `booking_conversation_requests` under the 90-day technical-receipt policy using `c24_concluded_at` and the private keyset cursor. | Requires the C2.4 dedicated role, valid tenant policy, no hold, and safe lifecycle state. A held/uncertain target is deferred and the bounded cursor advances; a false `batch_clear` is not a completed sweep. Other webhook/idempotency rows are not covered by this claim. No successful live run is evidenced. |
| C2.4 replay and suppression metadata | SQL100 records verified immutable receipt conclusions. SQL103–104 expire only source fences with that conclusion, exact purged-source lineage, receipt-cleanup evidence and an independently retained checkpoint binding. Derived retention audit records inherit the same conclusion. SQL102/104 bound target lock waits and yield at batch boundaries. | Current policy and holds remain authoritative. Unknown historical dates, idle watermarks, and separate erasure audit evidence still require reconciliation. Checkpoint availability, independent recovery-store operation, and throughput at actual load remain operational gates. |
| `booking_stay_content` | Migration 089's hotel sweep and migration 091's hotel lifecycle functions archive completed allocation state or purge eligible stay content after completion/lineage checks. | The 12-month period applies to eligible content only. It does not set a period for outbox, audit, or replay fences/tombstones; the reviewed source has no cleanup path for the stay purge fences and tombstones. Current approved policy, no matching hold, valid completion/allocation evidence, and safe terminal state are required. Schedule and tenant policy are unverified. |
| `completed_bookings_and_stays` for ordinary managed bookings | Candidate SQL106 records immutable evidence for a new typed human completion of a finished managed minute allocation with corroborating receipt, tenant and subject. The private date check uses the allocation timezone and current approved retention of 1–12 calendar months. | Owner-only planning check. The application role retains privileged booking write capabilities, so validate actual writer roles and independent evidence before giving this record destructive authority. Review unmanaged and historical records using contemporaneous proof. Build scoped redaction or removal, billing separation, dependent-copy reconciliation, replay protection, and restore verification before scheduling expiry. |
| Worker capability payload (`c24_private.worker_capabilities`) | Migration 093 stores a short-lived JSON payload containing booking/customer and confirmation details. Migration 094 scrubs completed and expired unused payloads. Candidate SQL112 extends the owner-only bounded cleanup to an expired consumed orphan when neither exact capability nor transaction context remains, preserving hashes and replay tombstones. The independent minute job runs at most ten batches of 100 and reports only aggregate overdue age. | Verify an authorized runtime principal and actual scheduled execution. Matching active or uncertain contexts are preserved for reconciliation. Backup and external copies require separate evidence. Capability tombstones remain subject to their accounting and replay obligations. |
| Encrypted export snapshots | Snapshot access expires at 15 minutes. The dedicated minute job deletes chunks for expired operations independently of primary-data flags. | Verify schedule, throughput and overdue age in the target environment. Failed or locked work remains due for retry. |
| Other account, organization, consent, billing, audit, provider, log, cache, and backup records | No universal automatic expiry is established by this runbook. Their category and legal-hold rules require the approved controller schedule and specific owner workflow. | Do not infer a retention period from code defaults, technical receipt maxima, or the DPA draft. Keep records with a hold or unresolved legal/accounting basis until the authorized owner resolves it. |

SQL108 adds a separate owner-only preflight for the manual Dashboard subset.
Historical booking provenance quarantine (candidate migration 115) is not a
retention deadline or deletion authority. Keep Staging traffic, delivery and
calendar/booking workers drained and external dispatch disabled until the
controller approves the exact original cutover inventory and validates all
relevant application and direct-client visibility gates. Counts, absent
contact references, a current timestamp, or a later audit marker alone are
not proof of historical identity, creation, completion, or synthetic origin.
New contactless manual guest bookings must not be classified by null contact.

An authorized database owner (not the API/service role) must reconcile the
original inventory in a read-only session, verify each organization/booking
pair still exists, and record an opaque controller review reference, actual
review time, reason `historical_provenance_unverified`, and approved finite
next review deadline (no more than 90 days after review). Keep identifiers
and source evidence in the restricted controller case, not logs, tickets,
or this document. In an explicit read committed transaction, insert only
those approved exact pairs into `booking_provenance_quarantine`; assert
the enrolled rows and expected inventory match exactly before committing.
On lock contention, ambiguous evidence, an unexpected row or failed gate,
roll back and escalate. A migration or aggregate count never authorizes
enrollment. Verify held records cannot be read or mutated through ordinary
tenant interfaces; confirm valid newly created manual guest bookings remain
visible. Retain only aggregate results outside the restricted case.

The review date is an escalation deadline, never automatic release or
permission to continue a forgotten hold. At or before it, obtain a new
controller disposition with current applicable policy and independent
evidence. For an affirmatively authorized exact release, the database owner
appends the same pair, a distinct review reference and its actual later
review time to `booking_provenance_quarantine_releases` in a read committed
transaction. The original hold record is immutable. Recheck current lawful
processing, downstream copies and access before allowing traffic; unresolved
records remain isolated and require documented controller remediation, not a
silent deadline extension or a generic purge.

Before authorizing traffic after any restore, reconcile the exact current
quarantine and release inventory from the restricted controller record. An
older backup may predate the provenance registry or its enrollment. Keep the
restored database isolated until this independent review matches the current
inventory and authoritative journal verification succeeds.

Run `ordinary_completed_booking_retention_plan` with the exact organization
and booking IDs in a read-only read committed transaction. A busy tenant lock,
missing completion or current policy, any applicable hold, a source or
conversation link, payment or reminder state, provider or outbox link,
worker capability, ambiguous accounting or linked audit evidence returns no
candidate. A candidate identifies the exact booking, subject, policy version,
completion time, allocation revision and ordered request IDs. It always carries
`deletion_authorized=false`. The planner only recognizes the described structured
relationships and known ID references. Free text and unverified historical
copies still need reconciliation, and the result is a point-in-time observation.

The candidate SQL109 owner lifecycle consumes an exact independently
authenticated v4 ordinary-booking plan in one read committed transaction.
The separate operator workflow verifies coverage of all recoverable backups,
current policy pins and checkpoint readback before calling the SQL binding
and purge. Source writers and backup and authority administration must remain
frozen throughout this window. SQL109 revalidates current policy, holds,
immutable completion and receipt scope, known provider and financial
dependencies, and the locked allocation preimage. It establishes typed
booking-ID and request-ID fences before releasing claims, completion evidence
and the booking. Receipt deletion follows the protected parent cascade.
An unconsumed or mismatching binding cannot commit. The durable plan and
fences remain for replay and recovery with their own lifecycle obligation.
Accounting, unrelated audit and provider evidence are preserved. The narrow
path does not certify unknown free text, historical dependency attribution, or
payment or provider-linked bookings. No application or scheduler role is
granted execution, and actual owner credentials, independent custody,
operational verification and authorization are still required.

### Historical message quarantine and provenance review

With the lifecycle schema installed, ordinary message views and new exports
exclude records with missing or inconsistent source lineage. Exports built
before the quarantine filter are unavailable through the current reader.
The database owner can run `inventory_quarantined_messages` in a read-only,
read-committed transaction for one exact tenant and a controller case.
Each page contains opaque identifiers, reason codes, the supplied review
date, overdue status and a report digest. Keep the page and its digest in
the restricted controller case channel. Escalate overdue reviews to the
responsible controller for a dated disposition. The reconciliation report
does not authorize destructive retention or a historical timestamp change.

1. Open a review for one organization from an authenticated owner-and-MFA
   request. Bind every inventory request and evidence reference to that
   organization. Never search by phone, provider identifier, or content across
   tenants.
2. Before assessing retention eligibility, confirm the effective
   `messages_content` policy for that organization in the authorized policy
   registry: current version, validity window, retention period, erasure
   permission, and hold state. If policy is absent, expired, held, or
   inconsistent, record the review as blocked and stop. The legacy
   `organizations.message_retention_days` value, code defaults, sample
   policies, and `simulator_history_idle_hours` are not substitutes.
3. Use only a separately approved, read-only, tenant-scoped inventory that
   exposes the minimum evidence needed to link a source message to its
   contemporaneous trusted ingress receipt. Do not include message bodies,
   arbitrary JSON, credentials, or other tenants' data in the review package.
4. Mark provenance as verified only when existing trusted evidence binds the
   same organization, message, conversation, original subject, and receipt
   timestamp. Migration 070 deliberately leaves historical
   `c24_original_subject_id` unset; migration 074 stamps `c24_received_at` on
   new writes and does not reconstruct the historical timestamp. A current
   conversation/contact link or `messages.created_at` does not establish the
   missing original-subject attribution or C2.4 receipt anchor. A phone-number
   match, message ordering, cache, or text similarity does not establish those
   historical facts. Do not fill or backfill the missing C2.4 fields.
5. If any link is missing, contradictory, or depends on inference, document
   provenance as unknown and leave retention coverage open. Do not assign a
   guessed date, mark the record expired, or claim eligibility.
6. Store only the case ID, organization ID, opaque record reference, evidence
   artifact reference/hash, effective policy version, reviewer, review date,
   and the provenance outcome in the approved restricted channel. Keep content,
   phone numbers, raw receipts, and tokens out of logs, issue comments, and
   ordinary notes. A hash is a reference, not proof of completeness.
7. This review performs no update, deletion, hold change, policy write, purge
   invocation, or completion marking. Any later retention remediation requires
   a separate approved implementation and security review using the dedicated,
   tenant-bound retention authority. Until that path and its deployment are
   verified, overall message-retention coverage remains open.

For C2.4, a false/ineligible target result is a deferral, not a success receipt.

The operator-only `reconcile_legacy_message` procedure accepts an exact
tenant and source ID in a read-only database-owner transaction. It reports
which historical anchors are missing and authenticates an independently held
case digest when contemporaneous original subject and receipt evidence is
available. The case contains only typed identifiers and a restricted evidence
reference. A conflict or active scoped hold prevents a due disposition.
The procedure does not write historical anchors or authorize purging the source.

For verified source-fence expiry, the trusted recovery operator authenticates a
complete cumulative `c24-restore-v3` checkpoint, including its independently pinned
SHA-256, minimum sequence, backup identity and exact receipt-prune tuples. Once
the designated protected independent recovery store is approved and verified,
the operator seals the checkpoint there with `retain_receipt_prune_checkpoint`
and reads it back in a read-committed owner
transaction with `bind_retained_receipt_prune_checkpoint`. Source-fence and derived
audit expiry require these immutable bindings. The SQL lifecycle still rechecks
receipt conclusion, current policy, holds, tenant and source lineage at deletion.
Restore requires the externally authenticated checkpoint, current policy and hold
reconciliation, and replay of the matching operations before verification. The
verifier returns evidence while traffic stays quarantined. The beta gate requires
the independent signer/store and monitoring before the cumulative checkpoint
reaches its 10,000-entry or 2 MiB bounds. Rotation must preserve applicable older
backup evidence and needs verified backup inventory.
Database/authorization errors stop the run and do not silently invoke the
application DSN. The scheduler records only the error class, then raises a
failed-job signal. Preserve the cursor and retry after an authorized repair;
do not weaken holds or lifecycle checks to force the cursor clear.

Backups and worker-local simulator caches are separate copies. Erasure records
identify them as retained/pending; A06 does not purge existing backup objects
or prove worker-cache completion. Existing backups must not be deleted or
silently rewritten as an erasure shortcut. Any backup lifecycle, restore-time
re-erasure, or key rotation plan must preserve the ability to enforce
suppression barriers and must fail closed if their verification keys or
fingerprints are unavailable. Keep billing counters, A03 provider accounting,
and required audit evidence under their separately approved policies.

## Cutover and rollback gates

Do not enable execution flags until the controller's C05 approval, C01
cutover, migration and grants review, owner workflow, worker drain, and backup
and restore checks are complete. Apply migration 063 only after migrations
060, 061, and 062, and verify the installed schema and service grants. Drain
all application workers, inbox processing, and outbound senders; ensure no
uncertain provider attempts remain. Take a fresh protected backup. Restore it
to an isolated target, verify the restore, and confirm that deletion journals
and newer tombstones are replayed before reopening traffic. A backup existing
on disk is not evidence that restore and re-erasure work.

Check that client roles cannot write contacts directly and that every
production writer goes through the backend barrier-aware path. Confirm the
application identity cannot approve policies or rewrite immutable evidence.
The database service role is privileged within its service boundary; do not
present these grants as protection from a database administrator.

If a gate fails, stop the affected worker or route and leave the execution
flags off. Prefer a forward repair that preserves migration 063's operation,
barrier, policy, and event evidence. Do not drop lifecycle tables or reverse
barriers as a rollback shortcut. No remote migration, provider deletion, or
backup deletion is authorized by this runbook.

## Verification record

Record the deployed revision, migration verification, CI result, backup/restore
drill, isolated local test results, Valkey/Redis behavior, and any provider
simulation separately. On the reviewed Python 3.12 runtime, 221 focused
GDPR, PostgreSQL, Valkey, authorization, MFA, and accounting tests passed
(one opt-in backup test skipped in that run), followed by 89 A04/A05 and
multichannel worker regressions. The runtime/provenance suite passed 62
tests separately. These results do not certify production PostgreSQL, Valkey,
backup, provider, or legal behavior. The synthetic snapshot and backup/restore
proof passed separately: one opt-in PostgreSQL test encrypted a synthetic
`pg_dump` in memory before writing it, restored decrypted bytes through stdin
into a newly created isolated database, and verified the barrier, billing
counter/ledger, and decryptable export. No existing backup was deleted.
Only the temporary files created by that synthetic test were removed; three
new synthetic restore databases remain. The latest passing database on the
reviewed runtime is `melpis_a06_restore_989767dd93994917`; the previous passing
database is `melpis_a06_restore_ede0ae2ecd8b4b2e` and the earlier harness run is
`melpis_a06_restore_4f37335d522b4b61`. This proves a coherent snapshot,
not restoration of an older backup with a newer erasure journal. That
quarantine/reconciliation procedure remains a C01 operational gate.
CI status and final revision belong in the PR evidence. This runbook
does not certify a legal basis, retention schedule, or external deletion.
