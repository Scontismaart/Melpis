from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import asyncpg

from src.core.db.scoping import TenantScopedRepository, system_scope


class _RecoveryDiagnostics:
    """Request-local Test breadcrumbs. No exception, DB value or identifier leaves this boundary."""

    def __init__(self, paid_test, stage):
        self.data = getattr(paid_test, "lookup_diagnostics", None)
        self.stage = stage
        self.step = "transaction_open_exception"

    def reject(self, reason, *, transaction=None):
        if type(self.data) is dict:
            if "reason" not in self.data:
                self.data.update(stage=self.stage, reason=reason)
            if transaction is not None:
                self.data.setdefault("transaction", transaction)
                self.data.setdefault("failure_step", reason)

    @asynccontextmanager
    async def watch(self):
        try:
            yield
        except BaseException:
            # A failed exit may also mean that pool release failed after commit.
            self.reject(self.step, transaction="commit_unknown" if self.step == "commit_exception" else "unconfirmed")
            raise

    @asynccontextmanager
    async def body(self):
        self.step = "organization_lookup_exception"
        try:
            yield
        except BaseException:
            # Record the operation before asyncpg attempts rollback. Never infer its result.
            self.reject(self.step, transaction="unconfirmed")
            raise
        else:
            self.step = "commit_exception"


def _assert_regular_usage_type(event_type) -> None:
    # Protocol records must only be written by the dedicated trusted path.
    # In particular the generic outbox drain must not turn an arbitrary queued
    # ID/payload into an authorization record in usage_events.
    if isinstance(event_type, str) and event_type in {
        "system.quota_trust_epoch", "legacy_quota_admission", "system.quota_reservation",
        "system.provider_attempt",
    }:
        raise ValueError("Reserved quota protocol event type")


class BillingRepository(TenantScopedRepository):
    """Repository specializzato per abbonamenti, limiti, eventi di utilizzo e integrazione Stripe."""

    def __init__(self, pool):
        self.pool = pool

    # ── Usage events ──────────────────────────────────────────

    async def record_usage(
        self, organization_id: uuid.UUID | str, event_type: str, quantity: int = 1, metadata: dict | None = None
    ) -> dict:
        _assert_regular_usage_type(event_type)
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                INSERT INTO usage_events (id, organization_id, event_type,
                                          quantity, metadata)
                VALUES ($1, $2, $3, $4, $5::jsonb)
                RETURNING *
            """, uuid.uuid4(), organization_id, event_type, quantity,
            json.dumps(metadata or {}))
            return dict(row)

    async def record_usage_batch(
        self, organization_id: uuid.UUID | str, records: list[dict], *, block_ai: bool = False
    ) -> None:
        """Atomically persist provider usage attempts and optional unresolved hold."""
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        if not isinstance(records, list):
            raise ValueError("Usage records must be a list")
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for record in records:
                    event_type = record.get("event_type", "ai_response")
                    quantity = record.get("quantity", 1)
                    metadata = record.get("metadata", {})
                    _assert_regular_usage_type(event_type)
                    if (not isinstance(event_type, str) or not event_type.strip()
                            or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0
                            or not isinstance(metadata, dict)):
                        raise ValueError("Invalid usage record")
                    await conn.execute(
                        """INSERT INTO usage_events
                           (id, organization_id, event_type, quantity, metadata)
                           VALUES ($1, $2, $3, $4, $5::jsonb)""",
                        uuid.uuid4(), organization_id, event_type, quantity, json.dumps(metadata),
                    )
                if block_ai:
                    await conn.execute(
                        "UPDATE organizations SET ai_accounting_blocked = TRUE WHERE id = $1",
                        organization_id,
                    )

    @staticmethod
    async def _provider_reconciliation_member(conn, organization_id, actor_auth_user_id):
        member = await conn.fetchrow(
            """SELECT up.id AS profile_id, om.ruolo
                 FROM auth_access_lifecycle lifecycle
                 JOIN user_profiles up ON up.auth_user_id=lifecycle.auth_user_id
                 JOIN organization_memberships om ON om.user_id=up.id
                WHERE lifecycle.auth_user_id=$1 AND lifecycle.disabled_at IS NULL
                  AND om.organization_id=$2 AND om.joined_at IS NOT NULL
                  AND om.ruolo IN ('owner','manager')
                  AND NOT EXISTS (SELECT FROM gdpr_erasure_barriers b
                      WHERE b.organization_id=$2 AND b.scope='organization')
                FOR SHARE OF lifecycle, up, om""",
            actor_auth_user_id, organization_id,
        )
        if member is None:
            raise PermissionError("Active owner or manager membership is required")
        return member

    @staticmethod
    def _provider_evidence_matches_attempt(metadata, evidence, attempt_id, created_at) -> bool:
        from src.core.provider_evidence import (
            openrouter_cost_contract_required, openrouter_paid_contract_required, safe_provider_request_id,
        )

        # Manual v1 receipts cannot attest a pinned endpoint or exact USD spend.
        if (openrouter_cost_contract_required(metadata)
                or openrouter_paid_contract_required(metadata)
                or evidence.provider not in {"groq", "openrouter"}
                or metadata.get("provider") != evidence.provider
                or metadata.get("correlation_contract") != "openai_user"
                or metadata.get("client_correlation_id") != str(attempt_id)
                or evidence.provider_correlation_id != metadata.get("client_correlation_id")
                or not safe_provider_request_id(metadata.get("provider_request_id"))
                or metadata.get("provider_request_id") != evidence.provider_request_id):
            return False
        if not isinstance(created_at, datetime) or created_at.tzinfo is None:
            return False
        # Provider event time must be close to the durable local attempt start.
        return abs((evidence.provider_event_at - created_at.astimezone(timezone.utc)).total_seconds()) <= 900

    async def propose_provider_reconciliation(
        self, organization_id: uuid.UUID | str, attempt_id: uuid.UUID | str, *,
        actor_auth_user_id: uuid.UUID | str, aal: str, evidence, attestations: dict,
    ) -> int | None:
        """Record a non-resolving proposal backed by verified immutable evidence."""
        from src.core.provider_evidence import is_verified_provider_evidence, validate_attestations

        try:
            organization_id, attempt_id, actor_auth_user_id = map(
                lambda value: uuid.UUID(str(value)),
                (organization_id, attempt_id, actor_auth_user_id),
            )
        except (TypeError, ValueError, AttributeError):
            raise ValueError("Invalid reconciliation scope") from None
        if aal != "aal2":
            raise PermissionError("A verified MFA session is required")
        validate_attestations(attestations)
        if (not is_verified_provider_evidence(evidence)
                or evidence.attempt_id != attempt_id):
            raise ValueError("Verified immutable provider evidence is required")

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if await conn.fetchval(
                    "SELECT id FROM organizations WHERE id=$1 FOR UPDATE", organization_id,
                ) is None:
                    return None
                member = await self._provider_reconciliation_member(
                    conn, organization_id, actor_auth_user_id,
                )
                row = await conn.fetchrow(
                    """SELECT event_type,quantity,metadata,created_at FROM usage_events
                         WHERE organization_id=$1 AND id=$2 FOR UPDATE""",
                    organization_id, attempt_id,
                )
                if (row is None or row["event_type"] != "system.provider_attempt"
                        or row["quantity"] != 1):
                    return None
                metadata = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"])
                if (metadata.get("accounting_status") != "unresolved"
                        or metadata.get("outcome") == "in_flight"):
                    # Age is not terminality. A worker or provider may still finish.
                    return None
                if not self._provider_evidence_matches_attempt(
                    metadata, evidence, attempt_id, row["created_at"],
                ):
                    raise ValueError("Provider evidence has no verified unique attempt correlation")
                current_version = metadata.get("reconciliation_version", 0)
                if type(current_version) is not int or current_version < 0:
                    return None
                if metadata.get("reconciliation") is not None:
                    return None
                proposal_version = current_version + 1
                metadata["reconciliation_version"] = proposal_version
                metadata["reconciliation"] = {
                    "state": "proposed",
                    "version": proposal_version,
                    "proposed_by": str(actor_auth_user_id),
                    "proposed_at": datetime.now(timezone.utc).isoformat(),
                    "evidence_object_id": evidence.object_id,
                    "evidence_object_version_id": evidence.object_version_id,
                    "evidence_sha256": evidence.sha256,
                    "attestations": dict(attestations),
                    "original_outcome": metadata.get("outcome"),
                }
                updated = await conn.fetchval(
                    """UPDATE usage_events SET metadata=$3::jsonb
                         WHERE organization_id=$1 AND id=$2
                           AND metadata->>'accounting_status'='unresolved'
                           AND metadata->>'outcome'=$4
                           AND COALESCE((metadata->>'reconciliation_version')::int,0)=$5
                         RETURNING id""",
                    organization_id, attempt_id,
                    json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False),
                    metadata["outcome"], current_version,
                )
                if updated is None:
                    return None
                await conn.execute(
                    """INSERT INTO audit_log
                           (id,organization_id,user_id,auth_user_id,action,target_table,target_id,details)
                         VALUES($1,$2,$3,$4,'provider_attempt.reconciliation_proposed',
                                'usage_events',$5,$6::jsonb)""",
                    uuid.uuid4(), organization_id, member["profile_id"],
                    str(actor_auth_user_id), attempt_id,
                    json.dumps({"proposal_version": proposal_version,
                                "evidence_object_id": evidence.object_id,
                                "evidence_object_version_id": evidence.object_version_id,
                                "evidence_sha256": evidence.sha256,
                                "provider": evidence.provider}, sort_keys=True),
                )
                return proposal_version

    async def approve_provider_reconciliation(
        self, organization_id: uuid.UUID | str, attempt_id: uuid.UUID | str, *,
        actor_auth_user_id: uuid.UUID | str, aal: str, proposal_version: int,
        evidence, attestations: dict,
    ) -> bool:
        """Apply a proposed resolution after an independent AAL2 approval."""
        from src.core.provider_evidence import is_verified_provider_evidence, validate_attestations

        try:
            organization_id, attempt_id, actor_auth_user_id = map(
                lambda value: uuid.UUID(str(value)),
                (organization_id, attempt_id, actor_auth_user_id),
            )
        except (TypeError, ValueError, AttributeError):
            raise ValueError("Invalid reconciliation scope") from None
        if aal != "aal2":
            raise PermissionError("A verified MFA session is required")
        if type(proposal_version) is not int or proposal_version < 1:
            raise ValueError("Invalid proposal version")
        validate_attestations(attestations)
        if (not is_verified_provider_evidence(evidence)
                or evidence.attempt_id != attempt_id):
            raise ValueError("Verified immutable provider evidence is required")

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if await conn.fetchval(
                    "SELECT id FROM organizations WHERE id=$1 FOR UPDATE", organization_id,
                ) is None:
                    return False
                member = await self._provider_reconciliation_member(
                    conn, organization_id, actor_auth_user_id,
                )
                row = await conn.fetchrow(
                    """SELECT event_type,quantity,metadata,created_at FROM usage_events
                         WHERE organization_id=$1 AND id=$2 FOR UPDATE""",
                    organization_id, attempt_id,
                )
                if (row is None or row["event_type"] != "system.provider_attempt"
                        or row["quantity"] != 1):
                    return False
                metadata = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"])
                if (metadata.get("accounting_status") != "unresolved"
                        or metadata.get("outcome") == "in_flight"):
                    # Dual approval cannot substitute for verifiable worker fencing.
                    return False
                proposal = metadata.get("reconciliation")
                if (not isinstance(proposal, dict) or proposal.get("state") != "proposed"
                        or proposal.get("version") != proposal_version
                        or metadata.get("reconciliation_version") != proposal_version
                        or proposal.get("proposed_by") == str(actor_auth_user_id)
                        or proposal.get("evidence_object_id") != evidence.object_id
                        or proposal.get("evidence_object_version_id") != evidence.object_version_id
                        or proposal.get("evidence_sha256") != evidence.sha256):
                    return False
                if not self._provider_evidence_matches_attempt(
                    metadata, evidence, attempt_id, row["created_at"],
                ):
                    return False

                resolution = evidence.outcome
                reconciled_cost = None
                if resolution == "provider_usage_confirmed":
                    from src.core.provider_accounting import RawProviderUsage, provider_model_matches
                    from src.core.llm_routing import stima_costo_eur

                    usage = RawProviderUsage(
                        evidence.actual_model, evidence.prompt_tokens,
                        evidence.completion_tokens, evidence.total_tokens,
                    )
                    requested_model = metadata.get("requested_model")
                    if not provider_model_matches(requested_model, usage.actual_model):
                        raise ValueError("Provider evidence does not match the authorized attempt")
                    observed = (metadata.get("actual_model"), metadata.get("prompt_tokens"),
                                metadata.get("completion_tokens"), metadata.get("total_tokens"))
                    if any(value is not None for value in observed) and observed != (
                        usage.actual_model, usage.prompt_tokens,
                        usage.completion_tokens, usage.total_tokens,
                    ):
                        raise ValueError("Provider evidence conflicts with recorded metrics")
                    reconciled_cost = stima_costo_eur(
                        requested_model, usage.prompt_tokens, usage.completion_tokens,
                    )
                    if reconciled_cost is None:
                        raise ValueError("A verified model price is required before recovery")
                elif (resolution == "provider_confirms_not_billed"
                        and metadata.get("usage_present") is True):
                    raise ValueError("A provider response with usage cannot be marked not billed")

                original_outcome = metadata.get("outcome")
                metadata["original_outcome"] = original_outcome
                metadata["resolution"] = resolution
                metadata["provider_request_id"] = evidence.provider_request_id
                metadata["reconciled_by"] = str(actor_auth_user_id)
                metadata["reconciled_at"] = datetime.now(timezone.utc).isoformat()
                proposal.update({
                    "state": "approved",
                    "approved_by": str(actor_auth_user_id),
                    "approved_at": metadata["reconciled_at"],
                    "approval_attestations": dict(attestations),
                })
                if resolution == "provider_usage_confirmed":
                    metadata.update({
                        "accounting_status": "recorded",
                        "outcome": "provider_usage_confirmed",
                        "actual_model": evidence.actual_model,
                        "usage_present": True,
                        "prompt_tokens": evidence.prompt_tokens,
                        "completion_tokens": evidence.completion_tokens,
                        "total_tokens": evidence.total_tokens,
                        "estimated_cost_eur": reconciled_cost,
                    })
                else:
                    # The immutable artifact must explicitly state a terminal no-bill record.
                    metadata["accounting_status"] = "resolved"
                    metadata["outcome"] = "provider_confirmed_not_billed"
                updated = await conn.fetchval(
                    """UPDATE usage_events SET metadata=$3::jsonb
                         WHERE organization_id=$1 AND id=$2
                           AND metadata->>'accounting_status'='unresolved'
                           AND metadata->>'outcome'=$4
                           AND COALESCE((metadata->>'reconciliation_version')::int,0)=$5
                         RETURNING id""",
                    organization_id, attempt_id,
                    json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False),
                    original_outcome, proposal_version,
                )
                if updated is None:
                    return False
                audit_details = {
                    "resolution": resolution,
                    "provider": evidence.provider,
                    "evidence_object_id": evidence.object_id,
                    "evidence_object_version_id": evidence.object_version_id,
                    "evidence_sha256": evidence.sha256,
                    "proposal_version": proposal_version,
                }
                if resolution == "provider_usage_confirmed":
                    audit_details.update({
                        "actual_model": evidence.actual_model,
                        "prompt_tokens": evidence.prompt_tokens,
                        "completion_tokens": evidence.completion_tokens,
                        "total_tokens": evidence.total_tokens,
                        "estimated_cost_eur": reconciled_cost,
                    })
                await conn.execute(
                    """INSERT INTO audit_log
                           (id,organization_id,user_id,auth_user_id,action,target_table,target_id,details)
                         VALUES($1,$2,$3,$4,'provider_attempt.reconciled',
                                'usage_events',$5,$6::jsonb)""",
                    uuid.uuid4(), organization_id, member["profile_id"],
                    str(actor_auth_user_id), attempt_id,
                    json.dumps(audit_details, sort_keys=True, separators=(",", ":"), allow_nan=False),
                )
                await conn.execute(
                    """UPDATE organizations SET ai_accounting_blocked = (
                         EXISTS (SELECT 1 FROM governance_outbox
                                 WHERE organization_id = $1 AND event_kind = 'usage')
                         OR EXISTS (SELECT 1 FROM usage_events
                                    WHERE organization_id = $1
                                      AND metadata->>'accounting_status' = 'unresolved')
                       ) WHERE id = $1""",
                    organization_id,
                )
                return True

    async def list_provider_attempt_recovery(
        self, organization_id: uuid.UUID | str,
    ) -> list[dict]:
        """List minimal tenant-scoped recovery state for the billing dashboard."""
        try:
            organization_id = uuid.UUID(str(organization_id))
        except (TypeError, ValueError, AttributeError):
            raise ValueError("Invalid recovery scope") from None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT id AS attempt_id,created_at,metadata
                     FROM usage_events
                    WHERE organization_id=$1
                      AND event_type='system.provider_attempt'
                      AND metadata->>'accounting_status'='unresolved'
                    ORDER BY created_at,id
                    LIMIT 20""",
                organization_id,
            )
            attempt_ids = [row["attempt_id"] for row in rows]
            runtime_rows = await conn.fetch(
                """SELECT attempt_id,dispatch_state,
                          (lease_expires_at IS NULL OR lease_expires_at<=now()) AS lease_expired
                     FROM provider_attempt_runtime
                    WHERE organization_id=$1 AND attempt_id=ANY($2::uuid[])""",
                organization_id, attempt_ids,
            ) if attempt_ids else []
        runtime_by_id = {row["attempt_id"]: row for row in runtime_rows}
        result = []
        for row in rows:
            metadata = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"])
            runtime = runtime_by_id.get(row["attempt_id"])
            dispatch_state = runtime["dispatch_state"] if runtime else "unavailable"
            result.append({
                "attempt_id": str(row["attempt_id"]),
                "created_at": row["created_at"].isoformat(),
                "provider": metadata.get("provider"),
                "requested_model": metadata.get("requested_model"),
                "outcome": metadata.get("outcome"),
                "dispatch_state": dispatch_state,
                "can_recover": bool(runtime and runtime["lease_expired"] and dispatch_state in {
                    "prepared", "dispatching", "uncertain",
                }),
            })
        return result

    @staticmethod
    def _require_recent_aal2(aal, auth_time) -> None:
        now = datetime.now(timezone.utc).timestamp()
        if (aal != "aal2" or type(auth_time) is not int
                or auth_time > now + 60 or now - auth_time > 300):
            raise PermissionError("A recent MFA verification is required")

    @staticmethod
    async def _openrouter_cost_conflicted(conn, organization_id, attempt_id, metadata) -> bool:
        if metadata.get("provider_cost_conflict") is True:
            return True
        # A fenced sender can still append its correlated observation.
        return bool(await conn.fetchval(
            """SELECT EXISTS (
                 SELECT 1 FROM provider_attempt_evidence failure
                 JOIN provider_attempt_evidence dispatch
                  ON dispatch.worker_id=failure.worker_id
                  AND dispatch.lease_epoch=failure.lease_epoch
                  AND dispatch.event_type='dispatch_authorized'
                WHERE failure.organization_id=$1 AND failure.attempt_id=$2
                  AND dispatch.organization_id=$1 AND dispatch.attempt_id=$2
                  AND failure.event_type='provider_failure_uncertain'
                  AND failure.details->'provider_cost_conflict'='true'::jsonb
            )""", organization_id, attempt_id,
        ))

    @staticmethod
    async def _openrouter_route_authorized(conn, organization_id, attempt_id, route) -> bool:
        from src.core.provider_evidence import openrouter_route_sha256

        return bool(await conn.fetchval(
            """SELECT EXISTS (
                 SELECT 1 FROM provider_attempt_evidence
                  WHERE organization_id=$1 AND attempt_id=$2 AND event_type='dispatch_authorized'
                    AND details->>'openrouter_route_sha256'=$3
            )""", organization_id, attempt_id, openrouter_route_sha256(route),
        ))

    async def recover_provider_attempt(
        self, organization_id: uuid.UUID | str, attempt_id: uuid.UUID | str, *,
        actor_auth_user_id: uuid.UUID | str, aal: str, auth_time: int, paid_test=None,
    ) -> dict:
        """Fence an expired attempt, resolve only pre-dispatch or verified evidence.

        This one-person operation never accepts user-supplied metrics and never
        retries a provider POST. OpenRouter can be looked up separately when a
        generation ID was durably observed from its authenticated response.
        """
        from src.core.provider_evidence import (
            openrouter_cost_contract_required, openrouter_paid_contract_required, paid_openrouter_recovery_scope,
            safe_provider_generation_id, safe_provider_request_id, verified_free_route, verified_paid_route,
        )

        diag = _RecoveryDiagnostics(paid_test, "claim")
        try:
            organization_id, attempt_id, actor_auth_user_id = map(
                lambda value: uuid.UUID(str(value)),
                (organization_id, attempt_id, actor_auth_user_id),
            )
        except (TypeError, ValueError, AttributeError):
            diag.reject("invalid_scope")
            raise ValueError("Invalid recovery scope") from None
        try:
            self._require_recent_aal2(aal, auth_time)
        except PermissionError:
            diag.reject("recent_aal2_required")
            raise
        recovery_worker_id = uuid.uuid4()

        async with diag.watch(), self.pool.acquire() as conn, conn.transaction(), diag.body():
            org = await conn.fetchrow(
                "SELECT id,ai_accounting_blocked FROM organizations WHERE id=$1 FOR UPDATE", organization_id,
            )
            if org is None:
                diag.reject("organization_missing")
                return {"state": "unavailable"}
            diag.step = "membership_exception"
            member = await self._provider_reconciliation_member(
                conn, organization_id, actor_auth_user_id,
            )
            diag.step = "attempt_lookup_exception"
            row = await conn.fetchrow(
                """SELECT event_type,quantity,metadata,created_at FROM usage_events
                     WHERE organization_id=$1 AND id=$2 FOR UPDATE""",
                organization_id, attempt_id,
            )
            diag.step = "runtime_lookup_exception"
            runtime = await conn.fetchrow(
                """SELECT worker_id,lease_epoch,lease_expires_at,dispatch_state,
                          generation_id,provider_request_id
                     FROM provider_attempt_runtime
                    WHERE organization_id=$1 AND attempt_id=$2 FOR UPDATE""",
                organization_id, attempt_id,
            )
            if row is None:
                diag.reject("attempt_missing")
                return {"state": "unavailable"}
            if row["event_type"] != "system.provider_attempt" or row["quantity"] != 1:
                diag.reject("invalid_attempt")
                return {"state": "unavailable"}
            if runtime is None:
                diag.reject("runtime_missing")
                return {"state": "unavailable"}
            diag.step = "metadata_exception"
            metadata = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"])
            paid_route = verified_paid_route(metadata)
            if "openrouter_commercial_route" in metadata and runtime["dispatch_state"] != "prepared":
                # Never send commercial IDs to the legacy global recovery endpoint.
                return {"state": "verified" if metadata.get("cost_status") == "verified" else "uncertain"}
            if paid_test is not None and not openrouter_paid_contract_required(metadata):
                diag.reject("paid_contract_missing")
                return {"state": "unavailable"}
            if openrouter_paid_contract_required(metadata) and (
                member["ruolo"] != "owner" or not paid_openrouter_recovery_scope(
                    paid_test, paid_route, organization_id, actor_auth_user_id, attempt_id,
                )
            ):
                diag.reject("owner_required" if member["ruolo"] != "owner" else "paid_scope_mismatch")
                return {"state": "uncertain"}
            renewal = paid_test.recovery_only if paid_route is not None else None
            if paid_route is not None and (renewal is not None or paid_test.receipt_policy is not None):
                if paid_test.receipt_policy != ("text-cost-v2" if paid_test.recovery_parent else "text-cost-v1"):
                    diag.reject("renewal_policy")
                    return {"state": "uncertain"}
                if renewal != (attempt_id, runtime["generation_id"]):
                    diag.reject("renewal_binding")
                    return {"state": "uncertain"}
                if not safe_provider_generation_id(runtime["generation_id"]):
                    diag.reject("generation_id_invalid")
                    return {"state": "uncertain"}
                if runtime["dispatch_state"] not in {"uncertain", "verified"}:
                    diag.reject("renewal_state")
                    return {"state": "uncertain"}
            if metadata.get("accounting_status") in {"recorded", "resolved"}:
                if metadata.get("accounting_status") == "resolved":
                    state = "not_sent" if metadata.get("dispatch_state") == "not_sent" else "resolved"
                else:
                    state = metadata.get("dispatch_state", "verified")
                return {"state": state}
            if metadata.get("accounting_status") != "unresolved":
                diag.reject("accounting_state")
                return {"state": "unavailable"}
            if runtime["dispatch_state"] == "verified":
                # Metrics may be authentic while this version has no approved
                # EUR price for the actual model. Keep the tenant blocked and
                # report the precise unresolved condition instead of implying
                # that another recovery action can safely clear it.
                diag.reject("verified_cost_unavailable")
                return {"state": "verified_cost_unavailable"}

            diag.step = "lease_lookup_exception"
            lease_expired = runtime["lease_expires_at"] is None or await conn.fetchval(
                "SELECT $1::timestamptz <= now()", runtime["lease_expires_at"],
            )
            if not lease_expired:
                diag.reject("lease_active")
                return {"state": "worker_active"}

            if runtime["dispatch_state"] == "prepared":
                diag.step = "prepared_lookup_exception"
                # PREPARED is the only state in which the transport was never authorized.
                dispatched = await conn.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM provider_attempt_evidence
                         WHERE organization_id=$1 AND attempt_id=$2
                           AND event_type='dispatch_authorized')""",
                    organization_id, attempt_id,
                )
                if dispatched:
                    diag.reject("prepared_dispatch_conflict")
                    raise ValueError("Prepared state conflicts with durable dispatch evidence")
                next_epoch = runtime["lease_epoch"] + 1
                diag.step = "prepared_fence_exception"
                changed = await conn.fetchval(
                    """UPDATE provider_attempt_runtime
                          SET worker_id=NULL,lease_epoch=$3,lease_expires_at=NULL,
                              dispatch_state='not_sent',updated_at=now()
                        WHERE organization_id=$1 AND attempt_id=$2
                          AND lease_epoch=$4 AND dispatch_state='prepared'
                          AND lease_expires_at <= now() RETURNING attempt_id""",
                    organization_id, attempt_id, next_epoch, runtime["lease_epoch"],
                )
                if changed is None:
                    diag.reject("prepared_fence_race")
                    return {"state": "raced"}
                metadata.update({
                    "dispatch_state": "not_sent", "outcome": "provider_not_sent",
                    "accounting_status": "resolved", "failure_code": "worker_crashed_before_dispatch",
                    "actual_model": None, "usage_present": None,
                    "prompt_tokens": None, "completion_tokens": None,
                    "total_tokens": None, "latency_ms": None,
                    "estimated_cost_eur": None,
                })
                diag.step = "ledger_write_exception"
                await conn.execute(
                    "UPDATE usage_events SET metadata=$3::jsonb WHERE organization_id=$1 AND id=$2",
                    organization_id, attempt_id,
                    json.dumps(metadata, sort_keys=True, separators=(",", ":")),
                )
                diag.step = "not_sent_evidence_exception"
                await self._append_provider_attempt_evidence(
                    conn, organization_id, attempt_id, runtime["worker_id"],
                    runtime["lease_epoch"], "attempt_not_sent",
                    {"actor_auth_user_id": str(actor_auth_user_id),
                     "prior_epoch": runtime["lease_epoch"], "new_epoch": next_epoch},
                )
                diag.step = "audit_exception"
                await self._audit_provider_recovery(
                    conn, organization_id, attempt_id, actor_auth_user_id, member,
                    "provider_attempt.not_sent_recovered",
                    {"prior_epoch": runtime["lease_epoch"], "new_epoch": next_epoch},
                )
                diag.step = "hold_refresh_exception"
                await self._refresh_provider_accounting_block(conn, organization_id)
                return {"state": "not_sent"}

            if runtime["dispatch_state"] not in {"dispatching", "uncertain"}:
                diag.reject("dispatch_state")
                return {"state": runtime["dispatch_state"]}
            diag.step = "free_contract_exception"
            free_route = verified_free_route(metadata)
            if openrouter_cost_contract_required(metadata) and (
                free_route is None
                or await self._openrouter_cost_conflicted(conn, organization_id, attempt_id, metadata)
                or not await self._openrouter_route_authorized(conn, organization_id, attempt_id, free_route)
            ):
                diag.reject("free_contract_invalid")
                await self._refresh_provider_accounting_block(conn, organization_id)
                return {"state": "uncertain"}
            # The server grant names an expired lease. Check the entire chain
            # before consuming the slot, never infer authority from the latest worker.
            if renewal is not None:
                if not paid_route.get("endpoint_id") or not paid_test.experimental:
                    diag.reject("renewal_route")
                    return {"state": "uncertain"}
                if not org["ai_accounting_blocked"]:
                    diag.reject("renewal_hold_missing")
                    return {"state": "uncertain"}
                if runtime["lease_expires_at"] is None:
                    diag.reject("renewal_lease_missing")
                    return {"state": "uncertain"}
                if runtime["dispatch_state"] != "uncertain":
                    diag.reject("renewal_state")
                    return {"state": "uncertain"}
                parent = paid_test.recovery_parent
                prior_epoch = paid_test.prior_recovery_epoch
                if runtime["lease_epoch"] != prior_epoch:
                    diag.reject("renewal_epoch")
                    return {"state": "uncertain"}
                if parent is not None and runtime["worker_id"] != parent:
                    diag.reject("renewal_parent")
                    return {"state": "uncertain"}
                if metadata.get("controlled_fault") is not True:
                    diag.reject("controlled_fault_missing")
                    return {"state": "uncertain"}
                if metadata.get("provider_generation_id") != runtime["generation_id"]:
                    diag.reject("generation_id_mismatch")
                    return {"state": "uncertain"}
                diag.step = "renewal_history_exception"
                if not await conn.fetchval(
                    """SELECT count(*)=$4::int-1 AND count(*) FILTER (WHERE lease_epoch=2)=1
                              AND count(*) FILTER (WHERE lease_epoch=3
                                  AND details @> '{"recovery_only":true,"prior_epoch":2}'::jsonb)=1
                              AND count(*) FILTER (WHERE lease_epoch=$4 AND worker_id=$3)=1
                              AND ($4<4 OR count(*) FILTER (WHERE lease_epoch=4 AND details @> $5::jsonb)=1)
                              AND ($4<5 OR (
                                  count(*) FILTER (WHERE lease_epoch=5 AND details @> $6::jsonb)=1
                                  AND max(details->>'parent_worker') FILTER (WHERE lease_epoch=5)
                                    = max(worker_id::text) FILTER (WHERE lease_epoch=4)
                              ))
                       FROM provider_attempt_evidence
                       WHERE organization_id=$1 AND attempt_id=$2 AND event_type='recovery_claimed'""",
                    organization_id, attempt_id, runtime["worker_id"], prior_epoch,
                    json.dumps({"recovery_only": True, "prior_epoch": 3, "receipt_policy": "text-cost-v1",
                                "generation_id": runtime["generation_id"]}),
                    json.dumps({"recovery_only": True, "prior_epoch": 4, "receipt_policy": "text-cost-v2",
                                "generation_id": runtime["generation_id"]}),
                ):
                    diag.reject("renewal_history")
                    return {"state": "uncertain"}
            if paid_route is not None:
                diag.step = "dispatch_proof_exception"
                if await self._openrouter_cost_conflicted(conn, organization_id, attempt_id, metadata):
                    refusal = "cost_conflict"
                elif not await self._openrouter_route_authorized(conn, organization_id, attempt_id, paid_route):
                    refusal = "dispatch_route_mismatch"
                elif renewal is None and await conn.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM provider_attempt_evidence
                         WHERE organization_id=$1 AND attempt_id=$2 AND event_type='recovery_claimed')""",
                    organization_id, attempt_id,
                ):
                    refusal = "claim_already_spent"
                else:
                    refusal = None
                if refusal is not None:
                    # The original permit still admits only one window.
                    diag.step = "hold_refresh_exception"
                    await self._refresh_provider_accounting_block(conn, organization_id)
                    diag.reject(refusal)
                    return {"state": "uncertain"}

            # Fence the expired sender. A replacement can only reconcile, never POST.
            diag.step = "fence_exception"
            next_epoch = runtime["lease_epoch"] + 1
            changed = await conn.fetchval(
                """UPDATE provider_attempt_runtime
                      SET worker_id=$3,lease_epoch=$4,
                          lease_expires_at=now()+interval '30 seconds',
                          dispatch_state='uncertain',updated_at=now()
                    WHERE organization_id=$1 AND attempt_id=$2
                      AND lease_epoch=$5 AND dispatch_state IN ('dispatching','uncertain')
                      AND (lease_expires_at IS NULL OR lease_expires_at<=now())
                    RETURNING attempt_id""",
                organization_id, attempt_id, recovery_worker_id, next_epoch,
                runtime["lease_epoch"],
            )
            if changed is None:
                diag.reject("fence_race")
                return {"state": "raced"}
            metadata.update({
                "dispatch_state": "uncertain",
                "outcome": "uncertain" if metadata.get("outcome") == "in_flight"
                           else metadata.get("outcome"),
                "failure_code": metadata.get("failure_code") or "worker_lease_expired",
            })
            diag.step = "ledger_write_exception"
            await conn.execute(
                "UPDATE usage_events SET metadata=$3::jsonb WHERE organization_id=$1 AND id=$2",
                organization_id, attempt_id,
                json.dumps(metadata, sort_keys=True, separators=(",", ":")),
            )
            diag.step = "fence_evidence_exception"
            await self._append_provider_attempt_evidence(
                conn, organization_id, attempt_id, runtime["worker_id"],
                runtime["lease_epoch"], "worker_fenced",
                {"new_epoch": next_epoch, "actor_auth_user_id": str(actor_auth_user_id)},
            )
            diag.step = "claim_evidence_exception"
            await self._append_provider_attempt_evidence(
                conn, organization_id, attempt_id, recovery_worker_id,
                next_epoch, "recovery_claimed", {"provider": metadata.get("provider"),
                    **({"recovery_only": True, "prior_epoch": prior_epoch, "receipt_policy": paid_test.receipt_policy,
                        **({"parent_worker": str(parent)} if parent is not None else {}),
                        "generation_id": runtime["generation_id"]} if renewal is not None else {})},
            )

            # A stale worker may have durably appended the exact response after
            # it lost its lease. It is usable only with its matching dispatch proof.
            diag.step = "late_evidence_exception"
            response_evidence = await conn.fetchrow(
                """SELECT lease_epoch,worker_id,details
                     FROM provider_attempt_evidence
                    WHERE organization_id=$1 AND attempt_id=$2
                      AND event_type='provider_response_verified'
                    ORDER BY created_at,id LIMIT 1""",
                organization_id, attempt_id,
            )
            if response_evidence is not None and paid_route is None:
                dispatch_proof = await conn.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM provider_attempt_evidence
                         WHERE organization_id=$1 AND attempt_id=$2 AND worker_id=$3
                           AND lease_epoch=$4 AND event_type='dispatch_authorized')""",
                    organization_id, attempt_id,
                    response_evidence["worker_id"], response_evidence["lease_epoch"],
                )
                reconciled = False
                if dispatch_proof:
                    reconciled = await self._apply_provider_response_evidence(
                        conn, organization_id, attempt_id, actor_auth_user_id, member,
                        metadata, runtime, response_evidence,
                    )
                if reconciled:
                    await self._refresh_provider_accounting_block(conn, organization_id)
                    return {"state": "verified"}

            generation_id = runtime["generation_id"]
            request_id = runtime["provider_request_id"]
            diag.step = "identifier_lookup_exception"
            if not generation_id or not request_id:
                id_events = await conn.fetch(
                    """SELECT details FROM provider_attempt_evidence
                         WHERE organization_id=$1 AND attempt_id=$2
                           AND event_type='provider_ids_observed'
                           AND EXISTS (
                               SELECT 1 FROM provider_attempt_evidence dispatch
                                WHERE dispatch.organization_id=$1
                                  AND dispatch.attempt_id=$2
                                  AND dispatch.worker_id=provider_attempt_evidence.worker_id
                                  AND dispatch.lease_epoch=provider_attempt_evidence.lease_epoch
                                  AND dispatch.event_type='dispatch_authorized'
                           )
                         ORDER BY created_at,id""",
                    organization_id, attempt_id,
                )
                candidates = set()
                request_candidates = set()
                for item in id_events:
                    details = json.loads(item["details"]) if isinstance(item["details"], str) else dict(item["details"])
                    candidate = details.get("generation_id")
                    if candidate is not None:
                        candidates.add(candidate)
                    request_candidate = details.get("provider_request_id")
                    if request_candidate is not None:
                        request_candidates.add(request_candidate)
                if not generation_id and len(candidates) == 1:
                    generation_id = next(iter(candidates))
                if not request_id and len(request_candidates) == 1:
                    request_id = next(iter(request_candidates))
            if metadata.get("provider") != "openrouter" or not safe_provider_generation_id(generation_id):
                diag.step = "audit_exception"
                await self._audit_provider_recovery(
                    conn, organization_id, attempt_id, actor_auth_user_id, member,
                    "provider_attempt.recovery_blocked",
                    {"reason": "provider_evidence_unavailable", "lease_epoch": next_epoch},
                )
                diag.step = "hold_refresh_exception"
                await self._refresh_provider_accounting_block(conn, organization_id)
                diag.reject("wrong_provider" if metadata.get("provider") != "openrouter" else "generation_id_invalid")
                return {"state": "uncertain"}
            if request_id is not None and not safe_provider_request_id(request_id):
                diag.reject("request_id_invalid")
                return {"state": "uncertain"}
            diag.step = "identifier_write_exception"
            await conn.execute(
                """UPDATE provider_attempt_runtime
                      SET generation_id=$3,provider_request_id=$4,updated_at=now()
                    WHERE organization_id=$1 AND attempt_id=$2 AND worker_id=$5
                      AND lease_epoch=$6 AND dispatch_state='uncertain'""",
                organization_id, attempt_id, generation_id, request_id,
                recovery_worker_id, next_epoch,
            )
            diag.step = "hold_refresh_exception"
            await self._refresh_provider_accounting_block(conn, organization_id)
            diag.step = "lookup_preparation_exception"
            return {
                "state": "lookup_required", "organization_id": organization_id,
                "attempt_id": attempt_id, "recovery_worker_id": recovery_worker_id,
                "lease_epoch": next_epoch, "generation_id": generation_id,
                "provider_request_id": request_id, "provider": metadata["provider"],
                "requested_model": metadata["requested_model"],
                "attempt_created_at": row["created_at"],
                "free_route": free_route,
                **({"observed_cost": metadata.get("observed_provider_cost_usd")} if renewal is not None else {}),
                **({"paid_route": paid_route, "chat_tier": metadata.get("chat_service_tier")}
                   if paid_route is not None else {}),
            }

    async def finalize_openrouter_recovery(
        self, organization_id: uuid.UUID | str, attempt_id: uuid.UUID | str, *,
        actor_auth_user_id: uuid.UUID | str, aal: str, auth_time: int,
        recovery_worker_id: uuid.UUID, lease_epoch: int, evidence, paid_test=None,
    ) -> bool:
        from src.core.llm_routing import stima_costo_eur
        from src.core.provider_recovery import is_verified_openrouter_generation, is_verified_openrouter_identity
        from src.core.provider_evidence import (
            openrouter_cost_contract_required, openrouter_paid_contract_required,
            paid_openrouter_recovery_scope, paid_openrouter_usage_within_budget,
            openrouter_route_sha256, parse_stored_provider_usd, verified_free_route, verified_paid_route,
        )
        from src.core.openrouter_recovery_models import (
            recovery_model_matches, reviewed_recovery_binding,
        )

        diag = _RecoveryDiagnostics(paid_test, "finalize")
        try:
            organization_id, attempt_id, actor_auth_user_id = map(
                lambda value: uuid.UUID(str(value)),
                (organization_id, attempt_id, actor_auth_user_id),
            )
        except (TypeError, ValueError, AttributeError):
            diag.reject("invalid_scope")
            return False
        try:
            self._require_recent_aal2(aal, auth_time)
        except PermissionError:
            diag.reject("recent_aal2_required")
            raise
        if type(recovery_worker_id) is not uuid.UUID or type(lease_epoch) is not int or lease_epoch < 1:
            diag.reject("invalid_fence")
            return False
        if not is_verified_openrouter_identity(evidence):
            diag.reject("unverified_identity")
            return False
        async with diag.watch(), self.pool.acquire() as conn, conn.transaction(), diag.body():
            if await conn.fetchval(
                "SELECT id FROM organizations WHERE id=$1 FOR UPDATE", organization_id,
            ) is None:
                diag.reject("organization_missing")
                return False
            diag.step = "membership_exception"
            member = await self._provider_reconciliation_member(
                conn, organization_id, actor_auth_user_id,
            )
            diag.step = "attempt_lookup_exception"
            row = await conn.fetchrow(
                """SELECT event_type,quantity,metadata,created_at FROM usage_events
                     WHERE organization_id=$1 AND id=$2 FOR UPDATE""",
                organization_id, attempt_id,
            )
            diag.step = "runtime_lookup_exception"
            runtime = await conn.fetchrow(
                """SELECT worker_id,lease_epoch,lease_expires_at,dispatch_state,
                          generation_id,provider_request_id
                     FROM provider_attempt_runtime
                    WHERE organization_id=$1 AND attempt_id=$2 FOR UPDATE""",
                organization_id, attempt_id,
            )
            if row is None or runtime is None:
                diag.reject("attempt_missing" if row is None else "runtime_missing")
                return False
            if row["event_type"] != "system.provider_attempt" or row["quantity"] != 1:
                diag.reject("invalid_attempt")
                return False
            if runtime["worker_id"] != recovery_worker_id:
                diag.reject("worker_mismatch")
                return False
            if runtime["lease_epoch"] != lease_epoch:
                diag.reject("epoch_mismatch")
                return False
            if runtime["dispatch_state"] != "uncertain":
                diag.reject("dispatch_state")
                return False
            if runtime["lease_expires_at"] is None:
                diag.reject("lease_missing")
                return False
            diag.step = "lease_lookup_exception"
            if not await conn.fetchval("SELECT $1::timestamptz > now()", runtime["lease_expires_at"]):
                diag.reject("lease_expired")
                return False
            if runtime["generation_id"] != evidence.generation_id:
                diag.reject("generation_id_mismatch")
                return False
            if evidence.attempt_id != attempt_id or evidence._issuer is None:
                diag.reject("attempt_binding")
                return False
            diag.step = "metadata_exception"
            metadata = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"])
            if metadata.get("accounting_status") != "unresolved" or metadata.get("provider") != "openrouter":
                diag.reject("accounting_state" if metadata.get("accounting_status") != "unresolved" else "wrong_provider")
                return False
            expected_request_id = runtime["provider_request_id"]
            if expected_request_id is not None and evidence.request_id != expected_request_id:
                diag.reject("request_id_mismatch")
                return False
            try:
                diag.step = "cost_parse_exception"
                cost_usd = parse_stored_provider_usd(evidence.provider_cost_usd)
                prior_observation = metadata.get("observed_provider_cost_usd")
                if prior_observation is not None:
                    diag.step = "observation_parse_exception"
                    prior_observation = parse_stored_provider_usd(prior_observation)
            except ValueError:
                diag.reject(diag.step)
                return False
            diag.step = "contract_exception"
            if "openrouter_commercial_route" in metadata:
                return False
            free_route = verified_free_route(metadata)
            paid_route = verified_paid_route(metadata)
            if openrouter_paid_contract_required(metadata) and (
                member["ruolo"] != "owner" or not paid_openrouter_recovery_scope(
                    paid_test, paid_route, organization_id, actor_auth_user_id, attempt_id,
                )
            ):
                diag.reject("owner_required" if member["ruolo"] != "owner" else "paid_scope_mismatch")
                return False
            text_cost = paid_route is not None and paid_test.receipt_policy in ("text-cost-v1", "text-cost-v2")
            if paid_route is not None and (text_cost or paid_test.recovery_only is not None
                                           or paid_test.receipt_policy is not None or lease_epoch >= 4):
                if not text_cost:
                    diag.reject("renewal_policy")
                    return False
                if paid_test.recovery_only != (attempt_id, evidence.generation_id):
                    diag.reject("renewal_binding")
                    return False
                parent = paid_test.recovery_parent
                if paid_test.receipt_policy != ("text-cost-v2" if parent else "text-cost-v1"):
                    diag.reject("renewal_policy")
                    return False
                if not paid_route.get("endpoint_id") or lease_epoch != paid_test.prior_recovery_epoch + 1:
                    diag.reject("renewal_route" if not paid_route.get("endpoint_id") else "renewal_epoch")
                    return False
                diag.step = "renewal_history_exception"
                if not await conn.fetchval(
                            """SELECT EXISTS(SELECT 1 FROM provider_attempt_evidence
                                WHERE organization_id=$1 AND attempt_id=$2 AND worker_id=$3 AND lease_epoch=$5
                                  AND event_type='recovery_claimed' AND details @> $4::jsonb)""",
                            organization_id, attempt_id, recovery_worker_id,
                            json.dumps({"receipt_policy": paid_test.receipt_policy, "generation_id": evidence.generation_id,
                                        "recovery_only": True, "prior_epoch": lease_epoch - 1,
                                        **({"parent_worker": str(parent)} if parent is not None else {})}), lease_epoch,
                        ):
                    diag.reject("renewal_history")
                    return False
            contract_route = paid_route or free_route
            if openrouter_cost_contract_required(metadata) or openrouter_paid_contract_required(metadata):
                if contract_route is None:
                    diag.reject("route_missing")
                    return False
                if evidence.route_binding != tuple(sorted(contract_route.items())):
                    diag.reject("route_binding")
                    return False
                if evidence.actual_model != contract_route["model"]:
                    diag.reject("model_mismatch")
                    return False
                if evidence.provider_name != contract_route["provider_name"]:
                    diag.reject("provider_mismatch")
                    return False
                diag.step = "dispatch_proof_exception"
                if not await self._openrouter_route_authorized(conn, organization_id, attempt_id, contract_route):
                    diag.reject("dispatch_route_mismatch")
                    return False
                diag.step = "cost_conflict_exception"
                if await self._openrouter_cost_conflicted(conn, organization_id, attempt_id, metadata):
                    diag.reject("cost_conflict")
                    return False
                diag.step = "cost_comparison_exception"
                cost_matches = (cost_usd == 0 if paid_route is None else (
                    0 < cost_usd <= parse_stored_provider_usd(paid_route["reserved_cost_usd"])
                    and prior_observation in (None, cost_usd)
                ))
                if not cost_matches:
                    diag.step = "conflict_ledger_exception"
                    metadata.update(provider_cost_conflict=True, provider_cost_usd=evidence.provider_cost_usd)
                    await conn.execute(
                        "UPDATE usage_events SET metadata=$3::jsonb WHERE organization_id=$1 AND id=$2",
                        organization_id, attempt_id,
                        json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False),
                    )
                    diag.step = "conflict_evidence_exception"
                    await self._append_provider_attempt_evidence(
                        conn, organization_id, attempt_id, recovery_worker_id, lease_epoch,
                        "provider_failure_uncertain", {
                            "failure_code": "openrouter_cost_conflict",
                            "provider_cost_usd": evidence.provider_cost_usd,
                            "provider_cost_conflict": True,
                        },
                    )
                    diag.reject("cost_observation_mismatch" if paid_route is not None and prior_observation not in (
                        None, cost_usd,
                    ) else "cost_outside_reserve")
                    return False
            elif evidence.route_binding is not None or not recovery_model_matches(
                metadata.get("requested_model"), evidence.actual_model, evidence.provider_cost_usd,
            ):
                diag.reject("model_binding")
                return False
            if not is_verified_openrouter_generation(evidence):
                diag.reject("unverified_generation")
                return False
            proof = {}
            diag.step = "receipt_validation_exception"
            if paid_route is not None and "endpoint_id" in paid_route:
                reported = evidence.service_tier == "default" and evidence.tier_source in ("chat", "generation")
                if text_cost:
                    from src.core.provider_recovery import text_cost_matches

                    if evidence.receipt_policy != paid_test.receipt_policy:
                        diag.reject("receipt_policy")
                        return False
                    if not text_cost_matches(paid_route, cost_usd, evidence.prompt_tokens, evidence.completion_tokens):
                        diag.reject("text_cost_mismatch")
                        return False
                    if paid_test.receipt_policy == "text-cost-v2":
                        proof["receipt_notes"] = list(evidence.receipt_notes)
                    proof.update(receipt_policy=evidence.receipt_policy,
                                 unreported_counters=list(evidence.unreported_counters))
                elif evidence.receipt_policy is not None:
                    diag.reject("unexpected_receipt_policy")
                    return False
                unreported = (text_cost and evidence.service_tier is None and evidence.tier_source == "unreported"
                              and metadata.get("chat_service_tier") is None)
                if evidence.endpoint_id != paid_route["endpoint_id"]:
                    diag.reject("endpoint_mismatch")
                    return False
                if not (reported or unreported):
                    diag.reject("tier_mismatch")
                    return False
                if metadata.get("controlled_fault") is not True:
                    diag.reject("controlled_fault_missing")
                    return False
                if prior_observation != cost_usd:
                    diag.reject("cost_observation_mismatch")
                    return False
                if evidence.tier_source == "chat" and metadata.get("chat_service_tier") != "default":
                    diag.reject("chat_tier_mismatch")
                    return False
                diag.step = "fault_proof_exception"
                if not await conn.fetchval(
                            """SELECT EXISTS (
                                 SELECT 1 FROM provider_attempt_evidence f
                                 JOIN provider_attempt_evidence d
                                   USING (organization_id, attempt_id, worker_id, lease_epoch)
                                WHERE f.organization_id=$1 AND f.attempt_id=$2
                                  AND d.organization_id=$1 AND d.attempt_id=$2
                                  AND f.event_type='provider_failure_uncertain'
                                  AND d.event_type='dispatch_authorized'
                                  AND d.details->>'openrouter_route_sha256'=$3
                                  AND f.details @> $4::jsonb)""",
                            organization_id, attempt_id, openrouter_route_sha256(paid_route),
                            json.dumps({"controlled_fault": True, "provider_generation_id": evidence.generation_id,
                                        "chat_service_tier": metadata.get("chat_service_tier"),
                                        "observed_provider_cost_usd": metadata["observed_provider_cost_usd"]}),
                        ):
                    diag.reject("fault_proof_mismatch")
                    return False
                proof.update(endpoint_id=evidence.endpoint_id, service_tier=evidence.service_tier,
                             tier_source=evidence.tier_source)
            diag.step = "budget_exception"
            if paid_route is not None and not paid_openrouter_usage_within_budget(
                paid_route, cost_usd, evidence.prompt_tokens, evidence.completion_tokens,
            ):
                diag.reject("usage_outside_budget")
                return False
            if contract_route is not None and (
                (evidence.reasoning_tokens is None and contract_route["reasoning_required"])
                or (evidence.reasoning_tokens is not None and (
                    type(evidence.reasoning_tokens) is not int
                    or not 0 <= evidence.reasoning_tokens <= evidence.completion_tokens
                ))
            ):
                diag.reject("reasoning_missing" if evidence.reasoning_tokens is None else "reasoning_invalid")
                return False
            binding = {}
            cost = None
            if paid_route is None:
                binding = reviewed_recovery_binding(
                    metadata["requested_model"], evidence.actual_model, evidence.provider_cost_usd,
                )
                cost = 0.0 if free_route is not None or binding is not None else stima_costo_eur(
                    metadata["requested_model"], evidence.prompt_tokens, evidence.completion_tokens,
                )
                if cost is None:
                    diag.reject("price_unavailable")
                    return False
            diag.step = "ledger_metadata_exception"
            now = datetime.now(timezone.utc).isoformat()
            metadata.update({
                "dispatch_state": "verified", "outcome": "provider_usage_reconciled",
                "accounting_status": "recorded", "actual_model": evidence.actual_model,
                "usage_present": True, "prompt_tokens": evidence.prompt_tokens,
                "completion_tokens": evidence.completion_tokens, "total_tokens": evidence.total_tokens,
                "latency_ms": evidence.latency_ms, "estimated_cost_eur": cost,
                "provider_generation_id": evidence.generation_id,
                "provider_request_id": evidence.request_id,
                "provider_cost_usd": evidence.provider_cost_usd,
                "application_outcome": "usage_reconciled_no_output_replayed",
                "failure_code": None, "reconciled_at": now,
                "reconciled_by": str(actor_auth_user_id),
                "reconciliation_source": "openrouter_generation_api",
            })
            metadata.update(binding or {}, **proof)
            if contract_route is not None:
                metadata.update(provider_name=evidence.provider_name,
                                native_tokens_reasoning=evidence.reasoning_tokens)
            diag.step = "fence_exception"
            fenced = await conn.fetchval(
                """UPDATE provider_attempt_runtime SET dispatch_state='verified',worker_id=NULL,
                          lease_expires_at=NULL,provider_request_id=$3,updated_at=now()
                    WHERE organization_id=$1 AND attempt_id=$2 AND worker_id=$4 AND lease_epoch=$5
                      AND dispatch_state='uncertain' AND lease_expires_at>now()
                    RETURNING attempt_id""",
                organization_id, attempt_id, evidence.request_id,
                recovery_worker_id, lease_epoch,
            )
            if fenced is None:
                diag.reject("fence_race")
                return False
            diag.step = "ledger_write_exception"
            await conn.execute(
                "UPDATE usage_events SET metadata=$3::jsonb WHERE organization_id=$1 AND id=$2",
                organization_id, attempt_id,
                json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False),
            )
            diag.step = "evidence_details_exception"
            details = {
                "generation_id": evidence.generation_id, "provider_request_id": evidence.request_id,
                "model": evidence.actual_model, "prompt_tokens": evidence.prompt_tokens,
                "completion_tokens": evidence.completion_tokens, "total_tokens": evidence.total_tokens,
                "latency_ms": evidence.latency_ms, "provider_cost_usd": evidence.provider_cost_usd,
                "estimated_cost_eur": cost, "finish_reason": evidence.finish_reason,
                "provider_created_at": evidence.created_at.isoformat(),
                "recovery_worker_id": str(recovery_worker_id), "lease_epoch": lease_epoch,
            }
            details.update(binding or {}, **proof)
            if contract_route is not None:
                details.update(provider_name=evidence.provider_name, upstream=contract_route["upstream"],
                               native_tokens_reasoning=evidence.reasoning_tokens)
            if paid_route is not None:
                details.update(reserved_cost_usd=paid_route["reserved_cost_usd"], gateway=paid_route["gateway"],
                               cost_currency="USD")
            diag.step = "generation_evidence_exception"
            await self._append_provider_attempt_evidence(
                conn, organization_id, attempt_id, recovery_worker_id, lease_epoch,
                "openrouter_generation_verified", details,
            )
            diag.step = "reconciliation_evidence_exception"
            await self._append_provider_attempt_evidence(
                conn, organization_id, attempt_id, recovery_worker_id, lease_epoch,
                "attempt_reconciled", {"source": "openrouter_generation_api"},
            )
            diag.step = "audit_exception"
            await self._audit_provider_recovery(
                conn, organization_id, attempt_id, actor_auth_user_id, member,
                "provider_attempt.reconciled", details,
            )
            diag.step = "hold_refresh_exception"
            await self._refresh_provider_accounting_block(conn, organization_id)
            return True

    async def _apply_provider_response_evidence(
        self, conn, organization_id, attempt_id, actor_auth_user_id, member,
        metadata, runtime, evidence_row,
    ) -> bool:
        from src.core.provider_accounting import RawProviderUsage, provider_model_matches
        from src.core.provider_evidence import (
            openrouter_cost_contract_required, openrouter_paid_contract_required, parse_stored_provider_usd,
            safe_provider_generation_id, verified_free_route,
        )
        from src.core.llm_routing import stima_costo_eur

        if openrouter_paid_contract_required(metadata):
            return False
        try:
            details = json.loads(evidence_row["details"]) if isinstance(evidence_row["details"], str) else dict(evidence_row["details"])
            usage = RawProviderUsage(
                details["actual_model"], details["prompt_tokens"],
                details["completion_tokens"], details["total_tokens"],
            )
            latency_ms = details["latency_ms"]
            if (type(latency_ms) is not int or latency_ms < 0
                    or not provider_model_matches(metadata.get("requested_model"), usage.actual_model)):
                return False
            free_route = verified_free_route(metadata)
            reasoning = details.get("reasoning_tokens")
            if openrouter_cost_contract_required(metadata) and (
                free_route is None or metadata.get("provider_cost_conflict") is True
                or usage.actual_model != free_route["model"]
                or details.get("provider_name") != free_route["provider_name"]
                or parse_stored_provider_usd(details.get("provider_cost_usd")) != 0
                or not safe_provider_generation_id(details.get("provider_generation_id"))
                or (runtime["generation_id"] is not None
                    and details.get("provider_generation_id") != runtime["generation_id"])
                or (runtime["provider_request_id"] is not None
                    and details.get("provider_request_id") != runtime["provider_request_id"])
                or (reasoning is None and free_route["reasoning_required"])
                or (reasoning is not None and (type(reasoning) is not int
                                                or not 0 <= reasoning <= usage.completion_tokens))
            ):
                return False
            cost = stima_costo_eur(
                metadata["requested_model"], usage.prompt_tokens, usage.completion_tokens,
            )
            if cost is None:
                return False
        except (KeyError, TypeError, ValueError):
            return False
        metadata.update({
            "dispatch_state": "verified", "outcome": "provider_usage_reconciled",
            "accounting_status": "recorded", "actual_model": usage.actual_model,
            "usage_present": True, "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens, "total_tokens": usage.total_tokens,
            "latency_ms": latency_ms, "estimated_cost_eur": cost,
            "provider_generation_id": details.get("provider_generation_id"),
            "provider_request_id": details.get("provider_request_id"),
            "application_outcome": "usage_reconciled_no_output_replayed",
            "reconciliation_source": "late_fenced_provider_response",
            "reconciled_by": str(actor_auth_user_id),
            "reconciled_at": datetime.now(timezone.utc).isoformat(),
        })
        if free_route is not None:
            metadata.update(provider_name=details["provider_name"], provider_cost_usd=details["provider_cost_usd"],
                            native_tokens_reasoning=details.get("reasoning_tokens"))
        fenced = await conn.fetchval(
            """UPDATE provider_attempt_runtime SET dispatch_state='verified',worker_id=NULL,
                      lease_expires_at=NULL,updated_at=now()
                WHERE organization_id=$1 AND attempt_id=$2 AND dispatch_state='uncertain'
                RETURNING attempt_id""",
            organization_id, attempt_id,
        )
        if fenced is None:
            return False
        await conn.execute(
            "UPDATE usage_events SET metadata=$3::jsonb WHERE organization_id=$1 AND id=$2",
            organization_id, attempt_id,
            json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False),
        )
        details.update({"estimated_cost_eur": cost, "source_epoch": evidence_row["lease_epoch"]})
        await self._append_provider_attempt_evidence(
            conn, organization_id, attempt_id, evidence_row["worker_id"],
            evidence_row["lease_epoch"], "attempt_reconciled", {"source": "late_fenced_provider_response"},
        )
        await self._audit_provider_recovery(
            conn, organization_id, attempt_id, actor_auth_user_id, member,
            "provider_attempt.reconciled", details,
        )
        return True

    @staticmethod
    async def _append_provider_attempt_evidence(
        conn, organization_id, attempt_id, worker_id, lease_epoch, event_type, details,
    ):
        await conn.execute(
            """INSERT INTO provider_attempt_evidence
               (id,organization_id,attempt_id,worker_id,lease_epoch,event_type,details)
               VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)""",
            uuid.uuid4(), organization_id, attempt_id, worker_id, lease_epoch,
            event_type, json.dumps(details, sort_keys=True, separators=(",", ":"), allow_nan=False),
        )

    @staticmethod
    async def _audit_provider_recovery(
        conn, organization_id, attempt_id, actor_auth_user_id, member, action, details,
    ):
        await conn.execute(
            """INSERT INTO audit_log
               (id,organization_id,user_id,auth_user_id,action,target_table,target_id,details)
               VALUES($1,$2,$3,$4,$5,'usage_events',$6,$7::jsonb)""",
            uuid.uuid4(), organization_id, member["profile_id"],
            str(actor_auth_user_id), action, attempt_id,
            json.dumps(details, sort_keys=True, separators=(",", ":"), allow_nan=False),
        )

    @staticmethod
    async def _refresh_provider_accounting_block(conn, organization_id):
        await conn.execute(
            """UPDATE organizations SET ai_accounting_blocked=(
                 EXISTS(SELECT 1 FROM governance_outbox
                         WHERE organization_id=$1 AND event_kind='usage')
                 OR EXISTS(SELECT 1 FROM usage_events
                            WHERE organization_id=$1
                              AND metadata->>'accounting_status'='unresolved')
               ) WHERE id=$1""",
            organization_id,
        )

    async def get_usage_by_month(
        self, organization_id: uuid.UUID | str, year: int, month: int
    ) -> list[dict]:
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT * FROM usage_events
                WHERE organization_id = $1
                  AND billing_month = $2
                ORDER BY created_at
            """, organization_id, date(year, month, 1))
            return [dict(r) for r in rows]

    async def get_usage_summary(
        self, organization_id: uuid.UUID | str, year: int, month: int
    ) -> dict[str, int]:
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT event_type, SUM(quantity)::int as total
                FROM usage_events
                WHERE organization_id = $1
                  AND billing_month = $2
                GROUP BY event_type
            """, organization_id, date(year, month, 1))
            return {r["event_type"]: r["total"] for r in rows}

    # ── Abbonamento & Limiti Organizzazione ──────────────────

    async def get_organization_billing(self, organization_id: uuid.UUID | str) -> dict:
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT stripe_customer_id, subscription_id, subscription_status,
                       plan, messages_used_this_period, messages_limit,
                       users_limit, whatsapp_numbers_limit,
                       current_period_start, current_period_end,
                       trial_start, trial_end, suspension_notified_at,
                       COALESCE((to_jsonb(o)->>'ai_accounting_blocked')::boolean, FALSE) AS ai_accounting_blocked
                FROM organizations o WHERE id = $1
            """, organization_id)
            if row is None:
                raise ValueError(f"Organization {organization_id} not found")
            return dict(row)

    async def get_org_subscription_state(self, org_id: uuid.UUID | str) -> dict | None:
        if isinstance(org_id, str):
            org_id = uuid.UUID(org_id)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT subscription_status, trial_end,
                       COALESCE((to_jsonb(o)->>'ai_accounting_blocked')::boolean, FALSE) AS ai_accounting_blocked,
                       messages_used_this_period, messages_limit
                FROM organizations o WHERE id = $1
            """, org_id)
            return dict(row) if row else None

    async def update_organization_billing(
        self, organization_id: uuid.UUID | str, data: dict
    ) -> dict:
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        allowed = {"stripe_customer_id", "subscription_id", "subscription_status", "plan",
                   "messages_used_this_period", "messages_limit", "users_limit", "whatsapp_numbers_limit",
                   "current_period_start", "current_period_end", "trial_start", "trial_end",
                   "suspension_notified_at", "ai_accounting_blocked"}
        if not data or not set(data) <= allowed:
            raise ValueError("Invalid billing fields")
        fields = (
            "stripe_customer_id", "subscription_id", "subscription_status", "plan",
            "messages_used_this_period", "messages_limit", "users_limit",
            "whatsapp_numbers_limit", "current_period_start", "current_period_end",
            "trial_start", "trial_end", "suspension_notified_at", "ai_accounting_blocked",
        )
        values = [organization_id]
        for field in fields:
            values.extend((field in data, data.get(field)))
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """UPDATE organizations SET
                    stripe_customer_id = CASE WHEN $2 THEN $3 ELSE stripe_customer_id END,
                    subscription_id = CASE WHEN $4 THEN $5 ELSE subscription_id END,
                    subscription_status = CASE WHEN $6 THEN $7 ELSE subscription_status END,
                    plan = CASE WHEN $8 THEN $9 ELSE plan END,
                    messages_used_this_period = CASE WHEN $10 THEN $11 ELSE messages_used_this_period END,
                    messages_limit = CASE WHEN $12 THEN $13 ELSE messages_limit END,
                    users_limit = CASE WHEN $14 THEN $15 ELSE users_limit END,
                    whatsapp_numbers_limit = CASE WHEN $16 THEN $17 ELSE whatsapp_numbers_limit END,
                    current_period_start = CASE WHEN $18 THEN $19 ELSE current_period_start END,
                    current_period_end = CASE WHEN $20 THEN $21 ELSE current_period_end END,
                    trial_start = CASE WHEN $22 THEN $23 ELSE trial_start END,
                    trial_end = CASE WHEN $24 THEN $25 ELSE trial_end END,
                    suspension_notified_at = CASE WHEN $26 THEN $27 ELSE suspension_notified_at END,
                    ai_accounting_blocked = CASE WHEN $28 THEN $29 ELSE ai_accounting_blocked END
                    WHERE id = $1
                    RETURNING stripe_customer_id, subscription_id, subscription_status,
                              plan, messages_used_this_period, messages_limit,
                              users_limit, whatsapp_numbers_limit,
                              current_period_start, current_period_end,
                              trial_start, trial_end""",
                *values,
            )
            return dict(row)

    async def set_subscription_status(
        self, organization_id: uuid.UUID | str, status: str
    ) -> None:
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE organizations SET subscription_status = $1 WHERE id = $2",
                status,
                organization_id,
            )

    async def check_message_usage(self, org_id: uuid.UUID | str) -> dict | None:
        if isinstance(org_id, str):
            org_id = uuid.UUID(org_id)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT messages_used_this_period, messages_limit
                FROM organizations WHERE id = $1
            """, org_id)
            return dict(row) if row else None

    async def increment_message_usage(
        self, organization_id: uuid.UUID | str, conn=None
    ) -> int | None:
        raise RuntimeError("Direct message usage increments are disabled; use the atomic A04 commit")

    async def _increment_message_usage(self, conn, org_id: uuid.UUID) -> int | None:
        raise RuntimeError("Direct message usage increments are disabled; use the atomic A04 commit")

    async def reset_message_usage(
        self,
        organization_id: uuid.UUID | str,
        period_start: datetime,
        period_end: datetime,
    ) -> None:
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        async with self.pool.acquire() as conn:
            await conn.execute(
                """UPDATE organizations
                   SET messages_used_this_period = 0,
                       current_period_start = $1,
                       current_period_end = $2
                   WHERE id = $3""",
                period_start,
                period_end,
                organization_id,
            )

    # ── Stripe Integration ────────────────────────────────────

    async def process_stripe_event(
        self, event_id: str, organization_id: uuid.UUID | str
    ) -> bool:
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        async with self.pool.acquire() as conn:
            try:
                await conn.execute(
                    "INSERT INTO processed_stripe_events (event_id, organization_id) VALUES ($1, $2)",
                    event_id,
                    organization_id,
                )
                return True
            except asyncpg.exceptions.UniqueViolationError:
                return False

    async def process_stripe_event_in_tx(
        self, conn, event_id: str, organization_id: uuid.UUID | str
    ) -> bool:
        """Like process_stripe_event but uses an existing connection/transaction
        so the dedup INSERT and the billing effect run atomically together."""
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        # ON CONFLICT does not poison the surrounding transaction on replay.
        return await conn.fetchval(
            "INSERT INTO processed_stripe_events (event_id, organization_id) VALUES ($1, $2) "
            "ON CONFLICT (event_id, organization_id) DO NOTHING RETURNING event_id",
            event_id, organization_id,
        ) is not None

    async def enqueue_governance(self, organization_id, event_kind: str, payload: dict) -> str:
        if event_kind not in {"audit", "usage"}:
            raise ValueError("Invalid governance kind")
        if not isinstance(payload, dict):
            raise ValueError("Governance payload must be an object")
        if event_kind == "usage":
            _assert_regular_usage_type(payload.get("event_type"))
            quantity = payload.get("quantity", 1)
            if (not isinstance(payload.get("event_type"), str)
                    or not payload["event_type"].strip()
                    or isinstance(quantity, bool) or not isinstance(quantity, int)
                    or quantity <= 0 or not isinstance(payload.get("metadata", {}), dict)):
                raise ValueError("Invalid usage governance payload")
        elif (not isinstance(payload.get("action"), str)
              or not payload["action"].strip()
              or not isinstance(payload.get("details", {}), dict)):
            raise ValueError("Invalid audit governance payload")
        # Reject poison messages before they can permanently hold the tenant's
        # accounting flag. The drain casts these fields to UUID in PostgreSQL.
        for key in ("user_id", "target_id"):
            value = payload.get(key)
            if value is not None:
                try:
                    uuid.UUID(str(value))
                except (TypeError, ValueError, AttributeError) as exc:
                    raise ValueError(f"Invalid audit {key}") from exc
        serialized = json.dumps(payload, default=str)
        if len(serialized.encode("utf-8")) > 64 * 1024:
            raise ValueError("Governance payload exceeds 64 KiB")
        event_id = uuid.uuid4()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT id FROM organizations WHERE id = $1::uuid FOR UPDATE", str(organization_id)
                )
                await conn.execute("""
                    INSERT INTO governance_outbox(id, organization_id, event_kind, payload)
                    VALUES ($1, $2::uuid, $3, $4::jsonb)
                """, event_id, str(organization_id), event_kind, serialized)
                if event_kind == "usage":
                    await conn.execute(
                        "UPDATE organizations SET ai_accounting_blocked = TRUE WHERE id = $1::uuid",
                        str(organization_id),
                    )
        return str(event_id)

    @system_scope("worker drains durable org-scoped governance events; every write includes organization_id")
    async def drain_governance_outbox(self, limit: int = 100) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("Governance drain limit must be between 1 and 1000")
        processed = 0
        # Lock organization first, as enqueue does, so clearing its hold cannot
        # race a newly queued event or deadlock a concurrent accounting writer.
        async with self.pool.acquire() as conn:
            organizations = await conn.fetch(
                "SELECT DISTINCT organization_id FROM governance_outbox ORDER BY organization_id LIMIT $1", limit
            )
            for organization in organizations:
                org_id = organization["organization_id"]
                async with conn.transaction():
                    await conn.execute("SELECT id FROM organizations WHERE id = $1 FOR UPDATE", org_id)
                    rows = await conn.fetch("""
                        SELECT * FROM governance_outbox WHERE organization_id = $1
                        ORDER BY created_at, id LIMIT $2 FOR UPDATE SKIP LOCKED
                    """, org_id, limit - processed)
                    for row in rows:
                        payload = row["payload"]
                        if isinstance(payload, str):
                            payload = json.loads(payload)
                        if row["event_kind"] == "usage":
                            _assert_regular_usage_type(payload.get("event_type"))
                            await conn.execute("""
                                INSERT INTO usage_events(id, organization_id, event_type, quantity, metadata)
                                VALUES ($1, $2, $3, $4, $5::jsonb) ON CONFLICT (id) DO NOTHING
                            """, row["id"], org_id, payload["event_type"], payload.get("quantity", 1),
                                json.dumps(payload.get("metadata", {})))
                        else:
                            await conn.execute("""
                                INSERT INTO audit_log(id, organization_id, user_id, auth_user_id,
                                                      action, target_table, target_id, details)
                                VALUES ($1, $2, $3::uuid, $4, $5, $6, $7::uuid, $8::jsonb)
                                ON CONFLICT (id) DO NOTHING
                            """, row["id"], org_id, payload.get("user_id"), payload.get("auth_user_id"),
                                payload["action"], payload.get("target_table"), payload.get("target_id"),
                                json.dumps(payload.get("details", {})))
                        await conn.execute("DELETE FROM governance_outbox WHERE id = $1 AND organization_id = $2", row["id"], org_id)
                        processed += 1
                    await conn.execute("""
                        UPDATE organizations SET ai_accounting_blocked = (
                            EXISTS (SELECT 1 FROM governance_outbox
                                    WHERE organization_id = $1 AND event_kind = 'usage')
                            OR EXISTS (SELECT 1 FROM usage_events
                                       WHERE organization_id = $1
                                         AND metadata->>'accounting_status' = 'unresolved')
                        ) WHERE id = $1
                    """, org_id)
                if processed >= limit:
                    break
        return processed

    async def update_plan_limits(
        self, organization_id: uuid.UUID | str, plan_slug: str
    ) -> dict:
        from src.core.billing.plans import get_plan
        plan = get_plan(plan_slug)
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """UPDATE organizations
                   SET plan = $1,
                       messages_limit = $2,
                       users_limit = $3,
                       whatsapp_numbers_limit = $4
                   WHERE id = $5
                   RETURNING stripe_customer_id, subscription_id, subscription_status,
                             plan, messages_used_this_period, messages_limit,
                             users_limit, whatsapp_numbers_limit,
                             current_period_start, current_period_end,
                             trial_start, trial_end""",
                plan_slug,
                plan.messages_limit,
                plan.users_limit,
                plan.whatsapp_numbers_limit,
                organization_id,
            )
            return dict(row)

    @system_scope("governance worker claims one tenant-bound commercial receipt for EU lookup")
    async def settle_next_commercial_receipt(self) -> str:
        """Rotate pending lookups. Network I/O is outside the claim transaction."""
        from hmac import compare_digest
        from src.core.provider_evidence import openrouter_key_binding, verified_commercial_route
        from src.core.provider_recovery import (
            ProviderReconciliationUnavailable, configured_openrouter_key, fetch_openrouter_generation,
        )

        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """SELECT r.organization_id, r.attempt_id, r.generation_id, u.metadata
                     FROM provider_attempt_runtime r
                     JOIN usage_events u ON u.organization_id=r.organization_id AND u.id=r.attempt_id
                    WHERE u.event_type='system.provider_attempt'
                      AND u.metadata ? 'openrouter_commercial_route'
                      AND u.metadata->>'cost_status' IS DISTINCT FROM 'verified'
                      AND u.metadata->>'provider_cost_conflict' IS DISTINCT FROM 'true'
                      AND (r.dispatch_state IN ('verified','uncertain')
                           OR (r.dispatch_state='dispatching' AND r.lease_expires_at < now()))
                      AND r.generation_id IS NOT NULL
                      AND r.updated_at < now() - interval '30 seconds'
                    ORDER BY r.updated_at, r.attempt_id LIMIT 1 FOR UPDATE OF r SKIP LOCKED"""
            )
            if row is None:
                return "idle"
            org_id, attempt_id = row["organization_id"], row["attempt_id"]
            await conn.execute(
                """UPDATE provider_attempt_runtime SET updated_at=now()
                    WHERE organization_id=$1 AND attempt_id=$2""", org_id, attempt_id,
            )
        metadata = row["metadata"]
        route = verified_commercial_route(json.loads(metadata) if isinstance(metadata, str) else metadata)
        try:
            key = configured_openrouter_key()
            if route is None or not compare_digest(route["key_binding"], openrouter_key_binding(key, attempt_id)):
                return "unavailable"
            raw = await fetch_openrouter_generation(
                key, row["generation_id"], gateway=route["gateway"], single_get=True,
            )
        except ProviderReconciliationUnavailable:
            return "unavailable"
        result = await self.reconcile_commercial_openrouter_receipt(
            org_id, attempt_id, raw, generation_id=row["generation_id"],
        )
        return result["status"]

    async def reconcile_commercial_openrouter_receipt(
        self,
        organization_id: uuid.UUID | str,
        attempt_id: uuid.UUID | str,
        raw_payload: bytes | dict,
        *,
        generation_id: str | None = None,
    ) -> dict:
        """Idempotently settle a commercial OpenRouter attempt from an authoritative receipt.

        Never releases budget holds on missing, mismatched, or over-reserve receipts.
        Works even when MELPIS_AI_SPEND_MODE=stop (kill switch preserves reconciliation).
        """
        from src.core.provider_evidence import (
            commercial_openrouter_usage_within_budget,
            openrouter_commercial_contract_required,
            openrouter_route_sha256,
            parse_stored_provider_usd,
            safe_provider_generation_id,
            verified_commercial_route,
        )
        from src.core.provider_recovery import (
            OpenRouterCostConflict,
            ProviderReconciliationUnavailable,
            verify_openrouter_generation,
        )

        org_uuid = uuid.UUID(str(organization_id))
        attempt_uuid = uuid.UUID(str(attempt_id))
        async with self.pool.acquire() as conn, conn.transaction():
            org = await conn.fetchrow(
                "SELECT id FROM organizations WHERE id=$1 FOR UPDATE", org_uuid,
            )
            if org is None:
                return {"status": "unavailable", "reason": "organization_missing"}
            row = await conn.fetchrow(
                """SELECT event_type, quantity, metadata, created_at
                     FROM usage_events
                    WHERE organization_id=$1 AND id=$2 FOR UPDATE""",
                org_uuid, attempt_uuid,
            )
            runtime = await conn.fetchrow(
                """SELECT worker_id, lease_epoch, dispatch_state, generation_id, provider_request_id
                     FROM provider_attempt_runtime
                    WHERE organization_id=$1 AND attempt_id=$2 FOR UPDATE""",
                org_uuid, attempt_uuid,
            )
            if (row is None or runtime is None or row["event_type"] != "system.provider_attempt"
                    or row["quantity"] != 1):
                return {"status": "unavailable", "reason": "attempt_missing"}
            metadata = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"])
            if not openrouter_commercial_contract_required(metadata):
                return {"status": "unavailable", "reason": "commercial_contract_missing"}
            route = verified_commercial_route(metadata)
            if route is None:
                return {"status": "unavailable", "reason": "commercial_route_invalid"}
            route_sha = openrouter_route_sha256(route)
            authorized = await conn.fetchval(
                """SELECT EXISTS(SELECT 1 FROM provider_attempt_evidence
                    WHERE organization_id=$1 AND attempt_id=$2
                      AND event_type='dispatch_authorized'
                      AND details->>'openrouter_route_sha256'=$3)""",
                org_uuid, attempt_uuid, route_sha,
            )
            if not authorized:
                return {"status": "unavailable", "reason": "dispatch_not_authorized"}

            target_gen = generation_id or runtime["generation_id"] or metadata.get("provider_generation_id")
            if not safe_provider_generation_id(target_gen):
                return {"status": "uncertain", "reason": "generation_id_missing"}
            if runtime["generation_id"] is not None and runtime["generation_id"] != target_gen:
                return {"status": "rejected", "reason": "generation_id_mismatch"}

            existing_reconciled = await conn.fetchrow(
                """SELECT e.details FROM provider_attempt_evidence e
                    WHERE e.organization_id=$1 AND e.attempt_id=$2
                      AND e.event_type='openrouter_generation_verified'
                    ORDER BY e.created_at, e.id
                    LIMIT 1""",
                org_uuid, attempt_uuid,
            )
            already_done = await conn.fetchval(
                """SELECT EXISTS(SELECT 1 FROM provider_attempt_evidence
                    WHERE organization_id=$1 AND attempt_id=$2
                      AND event_type='attempt_reconciled'
                      AND details->>'source'='openrouter_generation_api')""",
                org_uuid, attempt_uuid,
            )

            try:
                evidence = verify_openrouter_generation(
                    raw_payload,
                    generation_id=target_gen,
                    attempt_id=attempt_uuid,
                    requested_model=metadata["requested_model"],
                    attempt_created_at=row["created_at"],
                    expected_request_id=runtime["provider_request_id"],
                    commercial_route=route,
                )
            except OpenRouterCostConflict as conflict:
                ev = conflict.evidence
                conflict_worker = runtime["worker_id"] or uuid.uuid4()
                conflict_epoch = int(runtime["lease_epoch"])
                conflict_details = {
                    "generation_id": ev.generation_id,
                    "provider_request_id": ev.request_id,
                    "model": ev.actual_model,
                    "upstream": route["upstream"],
                    "provider_name": route["provider_name"],
                    "provider_cost_usd": ev.provider_cost_usd,
                    "reserved_cost_usd": route["reserved_cost_usd"],
                    "cost_currency": "USD",
                    "provider_cost_conflict": True,
                    "reason": "receipt_exceeds_reserve",
                }
                dup_conflict = await conn.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM provider_attempt_evidence
                        WHERE organization_id=$1 AND attempt_id=$2
                          AND event_type='provider_failure_uncertain'
                          AND details->>'provider_cost_conflict'='true'
                          AND details->>'generation_id'=$3
                          AND details->>'provider_cost_usd'=$4)""",
                    org_uuid, attempt_uuid, ev.generation_id, ev.provider_cost_usd,
                )
                if not dup_conflict:
                    await self._append_provider_attempt_evidence(
                        conn, org_uuid, attempt_uuid, conflict_worker, conflict_epoch,
                        "provider_failure_uncertain", conflict_details,
                    )
                metadata.update(
                    accounting_status="unresolved",
                    dispatch_state="uncertain",
                    cost_status="conflict",
                    provider_cost_usd=ev.provider_cost_usd,
                    provider_cost_conflict=True,
                    provider_generation_id=ev.generation_id,
                )
                await conn.execute(
                    "UPDATE usage_events SET metadata=$3::jsonb WHERE organization_id=$1 AND id=$2",
                    org_uuid, attempt_uuid,
                    json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False),
                )
                await conn.execute(
                    """UPDATE provider_attempt_runtime
                          SET dispatch_state='uncertain', generation_id=COALESCE(generation_id,$3),
                              updated_at=now()
                        WHERE organization_id=$1 AND attempt_id=$2""",
                    org_uuid, attempt_uuid, ev.generation_id,
                )
                await conn.execute(
                    "UPDATE organizations SET ai_accounting_blocked=TRUE WHERE id=$1",
                    org_uuid,
                )
                return {
                    "status": "cost_conflict",
                    "provider_cost_usd": ev.provider_cost_usd,
                    "reserved_cost_usd": route["reserved_cost_usd"],
                }
            except ProviderReconciliationUnavailable:
                return {"status": "rejected", "reason": "receipt_unverified"}

            if already_done and existing_reconciled is not None:
                prev = (json.loads(existing_reconciled["details"])
                        if isinstance(existing_reconciled["details"], str)
                        else dict(existing_reconciled["details"]))
                if (prev.get("generation_id") == evidence.generation_id
                        and prev.get("provider_cost_usd") == evidence.provider_cost_usd):
                    return {
                        "status": "already_reconciled",
                        "provider_cost_usd": evidence.provider_cost_usd,
                    }
                return {"status": "rejected", "reason": "duplicate_receipt_mismatch"}

            cost_usd = parse_stored_provider_usd(evidence.provider_cost_usd)
            if not commercial_openrouter_usage_within_budget(
                route, cost_usd, evidence.prompt_tokens, evidence.completion_tokens,
            ):
                return {"status": "rejected", "reason": "usage_outside_budget"}

            worker_id = runtime["worker_id"] or uuid.uuid4()
            lease_epoch = int(runtime["lease_epoch"])
            await conn.execute(
                """UPDATE provider_attempt_runtime
                      SET dispatch_state='verified',
                          generation_id=COALESCE(generation_id,$3),
                          provider_request_id=COALESCE(provider_request_id,$4),
                          updated_at=now()
                    WHERE organization_id=$1 AND attempt_id=$2""",
                org_uuid, attempt_uuid, evidence.generation_id, evidence.request_id,
            )
            metadata.update(
                accounting_status="recorded",
                dispatch_state="verified",
                cost_status="verified",
                actual_model=evidence.actual_model,
                prompt_tokens=evidence.prompt_tokens,
                completion_tokens=evidence.completion_tokens,
                total_tokens=evidence.total_tokens,
                reasoning_tokens=evidence.reasoning_tokens,
                provider_cost_usd=evidence.provider_cost_usd,
                provider_cost_conflict=False,
                provider_generation_id=evidence.generation_id,
                provider_request_id=evidence.request_id or metadata.get("provider_request_id"),
            )
            if evidence.anomalous_reasoning_tokens is not None:
                metadata["anomalous_reasoning_tokens"] = evidence.anomalous_reasoning_tokens
                metadata["reasoning_status"] = "inconsistent_not_billed_separately"
            if evidence.latency_ms is not None and metadata.get("latency_ms") is None:
                metadata["latency_ms"] = evidence.latency_ms
            if metadata.get("outcome") in {"in_flight", "invalid_usage", "deadline_exceeded", "transport_error"}:
                metadata["outcome"] = "reconciled"
            await conn.execute(
                "UPDATE usage_events SET metadata=$3::jsonb WHERE organization_id=$1 AND id=$2",
                org_uuid, attempt_uuid,
                json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False),
            )
            details = {
                "generation_id": evidence.generation_id,
                "provider_request_id": evidence.request_id,
                "model": evidence.actual_model,
                "upstream": route["upstream"],
                "provider_name": route["provider_name"],
                "gateway": route["gateway"],
                "prompt_tokens": evidence.prompt_tokens,
                "completion_tokens": evidence.completion_tokens,
                "total_tokens": evidence.total_tokens,
                "native_tokens_reasoning": evidence.reasoning_tokens,
                **({"anomalous_reasoning_tokens": evidence.anomalous_reasoning_tokens}
                   if evidence.anomalous_reasoning_tokens is not None else {}),
                "latency_ms": evidence.latency_ms,
                "provider_cost_usd": evidence.provider_cost_usd,
                "reserved_cost_usd": route["reserved_cost_usd"],
                "cost_currency": "USD",
                "finish_reason": evidence.finish_reason,
                "provider_created_at": evidence.created_at.isoformat(),
                "lease_epoch": lease_epoch,
            }
            await self._append_provider_attempt_evidence(
                conn, org_uuid, attempt_uuid, worker_id, lease_epoch,
                "openrouter_generation_verified", details,
            )
            await self._append_provider_attempt_evidence(
                conn, org_uuid, attempt_uuid, worker_id, lease_epoch,
                "attempt_reconciled", {"source": "openrouter_generation_api"},
            )
            await self._refresh_provider_accounting_block(conn, org_uuid)
            return {
                "status": "reconciled",
                "provider_cost_usd": evidence.provider_cost_usd,
                "reserved_cost_usd": route["reserved_cost_usd"],
            }

    @system_scope("risoluzione tenant da stripe_customer_id platform-unique")
    async def get_organization_by_stripe_customer(
        self, stripe_customer_id: str
    ) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, stripe_customer_id, subscription_status, plan, "
                "current_period_start "
                "FROM organizations WHERE stripe_customer_id = $1",
                stripe_customer_id,
            )
            if row is None:
                return None
            return dict(row)
