"""Bounded owner maintenance of ordinary SQL120 Meta receipts.

Use after all intake and worker processes enforce fragment freshness. On
restore run after policy and proof replay, before resuming traffic. The
database clock determines eligibility again, including on an older image.
No backup bytes, inbox payloads, Stripe facts or extended proofs are edited.
"""

from datetime import datetime, timezone
import os
from uuid import UUID

from src.core.gdpr.backup_coverage import _backups
from src.core.gdpr.checkpoint_pages import read_any_checkpoint
from src.core.gdpr.restore_checkpoint import RestoreBlocked
from src.core.gdpr.webhook_replay_proof import CATEGORY, _records, overdue_webhook_replay_proofs


async def expire_ordinary_webhook_receipts(
    conn, authority, store, org, inventory_bytes, *, latest_inventory_sha256,
    checkpoint_verification_key, checkpoint_encryption_key, apply=False,
):
    """Preview or expire one tenant batch. Repeat until the eligible count is zero.

    Use a dedicated owner connection. Independent pins can contain a signed
    disposition not yet applied to the live DB. Exclude its key even when
    only one of the active backups carries that disposition.
    """
    if type(org) is not UUID or not org.int or type(apply) is not bool or conn.is_in_transaction():
        raise RestoreBlocked("Dedicated webhook expiry session and exact tenant required")
    if apply and (os.getenv("GDPR_RETENTION_EXECUTION_ENABLED") != "true"
                  or os.getenv("GDPR_WEBHOOK_REPLAY_PROOF_TRANSITION_ENABLED") == "true"):
        raise RestoreBlocked("Ordinary webhook expiry is not operationally enabled")
    if not await conn.fetchval("""
        SELECT current_user=session_user
           AND current_user=pg_get_userbyid(relowner)
           AND to_regprocedure('public.renew_webhook_replay_proof(uuid,bytea,timestamptz,text,timestamptz,text,boolean)') IS NOT NULL
        FROM pg_catalog.pg_class WHERE oid='public.webhook_idempotency'::regclass
    """):
        raise RestoreBlocked("SQL122 webhook lifecycle owner required")

    authority.assert_paged_inventory(latest_inventory_sha256)
    pins, protected = {}, set()
    for backup, organizations, _, _ in _backups(
        inventory_bytes, latest_inventory_sha256, authority.installation_id, datetime.now(timezone.utc)
    ):
        if org not in organizations:
            continue
        pin = authority.checkpoint_pin(org, backup)
        payload = read_any_checkpoint(
            store, authority.installation_id, org, backup, pin,
            verification_key=checkpoint_verification_key, encryption_key=checkpoint_encryption_key,
        )
        if payload["version"] != "c24-restore-v5":
            raise RestoreBlocked("Current v5 webhook inventory required")
        pins[backup] = pin
        protected.update(_records(payload.get(CATEGORY, [])))

    # No store reads while holding the authority fence. Own the outermost
    # PG transaction so neither a promotion nor a hold can race the commit.
    with authority.guard_paged_checkpoints(org, latest_inventory_sha256, pins):
        async with conn.transaction(isolation="read_committed", readonly=not apply):
            await conn.execute("SET LOCAL TIME ZONE 'UTC'")
            if not await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended($1,606))", str(org)):
                raise RestoreBlocked("Webhook tenant busy")
            if not await conn.fetchval("SELECT public.webhook_ordinary_policy_current($1)", org):
                raise RestoreBlocked("Webhook expiry policy unavailable or held")
            overdue = await overdue_webhook_replay_proofs(conn, org)
            if apply:
                count = await conn.fetchval("""
                    WITH eligible AS (
                    SELECT receipt_key_sha256 FROM public.webhook_idempotency
                    WHERE organization_id=$1 AND created_at IS NOT NULL AND isfinite(concluded_at)
                    AND concluded_at <= statement_timestamp() - interval '90 days'
                    AND replay_review_at IS NULL AND replay_approval_sha256 IS NULL
                    AND receipt_key_sha256 <> ALL($2::bytea[])
                    AND public.webhook_ordinary_policy_current($1)
                    ORDER BY concluded_at, receipt_key_sha256 LIMIT 500
                    FOR UPDATE), removed AS (
                        DELETE FROM public.webhook_idempotency r USING eligible e
                        WHERE r.organization_id=$1 AND r.receipt_key_sha256=e.receipt_key_sha256
                          AND r.created_at IS NOT NULL AND r.concluded_at IS NOT NULL
                        RETURNING 1
                    ) SELECT count(*) FROM removed
                """, org, list(protected))
            else:
                count = await conn.fetchval("""
                    SELECT count(*) FROM (
                    SELECT receipt_key_sha256 FROM public.webhook_idempotency
                    WHERE organization_id=$1 AND created_at IS NOT NULL AND isfinite(concluded_at)
                    AND concluded_at <= statement_timestamp() - interval '90 days'
                    AND replay_review_at IS NULL AND replay_approval_sha256 IS NULL
                    AND receipt_key_sha256 <> ALL($2::bytea[])
                    AND public.webhook_ordinary_policy_current($1)
                    ORDER BY concluded_at, receipt_key_sha256 LIMIT 500
                    ) eligible
                """, org, list(protected))
    return {"eligible": count, "removed": count if apply else 0,
            "protected_checkpoint_keys": len(protected), "overdue_webhook_replay_proofs": overdue}
