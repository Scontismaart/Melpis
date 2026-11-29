"""Owner-only lifecycle for a verified global webhook receipt.

The receipt expires in place. The protected SQL117 digest continues to
exclude duplicates through the same uniqueness constraint.
"""

from datetime import datetime, timedelta, timezone
import os
from uuid import UUID

from src.core.gdpr.restore_checkpoint import RestoreBlocked
from src.core.gdpr.restore_journal import _hex


CATEGORY = "webhook_replay_proofs"
_FIELDS = {"receipt_key_sha256", "review_at", "approval_sha256"}
_MAX_RECORDS = 100_000


def parse_webhook_replay_proof(record):
    if (type(record) is not dict or record.keys() != _FIELDS
            or not _hex(record["receipt_key_sha256"], 64)
            or not _hex(record["approval_sha256"], 64)
            or type(record["review_at"]) is not str):
        raise ValueError("Invalid webhook replay proof")
    review_at = datetime.fromisoformat(record["review_at"])
    if review_at.utcoffset() != timedelta(0) or review_at.isoformat() != record["review_at"]:
        raise ValueError("Invalid webhook replay review deadline")
    return bytes.fromhex(record["receipt_key_sha256"]), review_at, record["approval_sha256"]


def _records(records):
    if type(records) not in (list, tuple) or len(records) > _MAX_RECORDS:
        raise RestoreBlocked("Webhook replay proof capacity exceeded")
    try:
        parsed = {parse_webhook_replay_proof(record)[0]: record for record in records}
    except (ValueError, TypeError, KeyError, OverflowError):
        raise RestoreBlocked("Invalid webhook replay proof") from None
    if len(parsed) != len(records):
        raise RestoreBlocked("Duplicate webhook replay proof")
    return parsed


async def _committed(conn, org, limit):
    available = await conn.fetchval(
        "SELECT to_regprocedure('public.apply_webhook_replay_proof(uuid,bytea,timestamp with time zone,text,boolean)') IS NOT NULL"
    )
    if not available:
        return None
    rows = await conn.fetch(
        """SELECT receipt_key_sha256,replay_review_at,replay_approval_sha256
             FROM public.webhook_idempotency WHERE organization_id=$1 AND created_at IS NULL
             ORDER BY receipt_key_sha256 LIMIT $2""", org, limit+1)
    if len(rows) > limit:
        raise RestoreBlocked("Webhook replay proof capacity exceeded")
    return {
        row["receipt_key_sha256"]: {
            "receipt_key_sha256": row["receipt_key_sha256"].hex(),
            "review_at": row["replay_review_at"].astimezone(timezone.utc).isoformat(),
            "approval_sha256": row["replay_approval_sha256"],
        } for row in rows
    }


async def capture_webhook_replay_proofs(conn, org, prior_records, pending_records, *, limit=_MAX_RECORDS):
    """Capture only committed proofs or still-due receipts under current policy."""
    prior = _records(prior_records)
    pending = _records(pending_records)
    committed = await _committed(conn, org, limit)
    if committed is None:
        if prior or pending:
            raise RestoreBlocked("Webhook replay proof schema unavailable")
        return []
    for digest, record in pending.items():
        if digest in committed:
            if committed[digest] != record:
                raise RestoreBlocked("Webhook replay proof disposition changed")
            continue
        _, review_at, approval = parse_webhook_replay_proof(record)
        if not await conn.fetchval(
            """SELECT public.webhook_replay_disposition_current($1,$3,$4)
                   AND public.webhook_receipt_replay_due($1,$2)""", org, digest, review_at, approval):
            raise RestoreBlocked("Webhook receipt lacks a verified and currently due conclusion")
    combined = committed | pending
    if len(combined) > limit or any(combined.get(key) != record for key, record in prior.items()):
        raise RestoreBlocked("Prior webhook replay proof is incomplete")
    return list(combined.values())


async def verify_webhook_replay_proofs(conn, org, records):
    expected = _records(records)
    if (await _committed(conn, org, len(expected)) or {}) != expected:
        raise RestoreBlocked("Webhook replay proof does not match the database")


async def _apply(conn, org, records, *, restore):
    for record in _records(records).values():
        digest, review_at, approval = parse_webhook_replay_proof(record)
        if not await conn.fetchval("SELECT public.apply_webhook_replay_proof($1,$2,$3,$4,$5)",
                                   org, digest, review_at, approval, restore):
            raise RestoreBlocked("Webhook replay proof rejected current evidence")
    await verify_webhook_replay_proofs(conn, org, records)


async def replay_webhook_replay_proofs(conn, org, records):
    """Use only in the quarantined restore coordinator with pinned v5 evidence."""
    if not conn.is_in_transaction():
        raise RestoreBlocked("Webhook proof replay requires the quarantined restore transaction")
    await _apply(conn, org, records, restore=True)


async def expire_inventory_covered_webhook_receipts(
    conn, authority, store, org, inventory_bytes, *, latest_inventory_sha256, **trust
):
    """Expire ordinary receipt metadata after all recoverable backups are covered."""
    from src.core.gdpr.backup_coverage import _backups, assess_backup_coverage
    from src.core.gdpr.checkpoint_pages import read_any_checkpoint
    from src.core.gdpr.restore_policy_state import verify_policy_state

    if (os.getenv("GDPR_RETENTION_EXECUTION_ENABLED") != "true"
            or os.getenv("GDPR_WEBHOOK_REPLAY_PROOF_TRANSITION_ENABLED") != "true"):
        raise RestoreBlocked("Webhook receipt transition is not operationally enabled")
    if (type(org) is not UUID or not org.int or not conn.is_in_transaction()
            or await conn.fetchval("SHOW transaction_isolation") != "read committed"
            or await conn.fetchval("SHOW transaction_read_only") != "off"):
        raise RestoreBlocked("Webhook receipt transition requires a writable owner transaction")
    await conn.fetchrow("SELECT id FROM public.organizations WHERE id=$1 FOR NO KEY UPDATE", org)
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text,606))", str(org))
    audit_at = trust.get("audit_at") or datetime.now(timezone.utc)
    trust = dict(trust, audit_at=audit_at)
    active_inventory = authority.assert_paged_inventory(latest_inventory_sha256)
    tip = authority.current()
    assess_backup_coverage(authority,store,inventory_bytes,latest_inventory_sha256=latest_inventory_sha256,**trust)
    observations, records = {}, None
    key_args = dict(verification_key=trust["checkpoint_verification_key"],
                    encryption_key=trust["checkpoint_encryption_key"])
    policy_args = dict(verification_key=trust["policy_verification_key"],
                       encryption_key=trust["policy_encryption_key"])
    for backup, organizations, _, _ in _backups(
        inventory_bytes, latest_inventory_sha256, authority.installation_id, audit_at,
    ):
        if org not in organizations:
            continue
        pin = authority.checkpoint_pin(org, backup)
        policy_pin = authority.policy_pin(org, backup)
        observations[backup] = pin, policy_pin
        payload = read_any_checkpoint(store, authority.installation_id, org, backup, pin, **key_args)
        if payload["version"] != "c24-restore-v5":
            raise RestoreBlocked("Every recoverable backup requires paged webhook proof coverage")
        evidence = payload.get(CATEGORY, [])
        if records is not None and evidence != records:
            raise RestoreBlocked("Webhook proof coverage differs across recoverable backups")
        records = evidence
        policy, _ = authority.read_policy(store, policy_pin, **policy_args)
        await verify_policy_state(conn, org, policy, installation_id=authority.installation_id,
                                  backup_id=backup, independent_pin=policy_pin, **policy_args)
    if records is None:
        raise RestoreBlocked("No independently covered backup for webhook receipt transition")
    async with conn.transaction():
        if await conn.fetchval("""SELECT EXISTS(
            SELECT FROM public.webhook_idempotency WHERE organization_id=$1 AND created_at IS NULL
                AND replay_review_at<=statement_timestamp())""", org):
            raise RestoreBlocked("Existing webhook replay proof is overdue for review")
        await _apply(conn, org, records, restore=False)
        if (authority.current() != tip
                or authority.assert_paged_inventory(latest_inventory_sha256) != active_inventory
                or any((authority.checkpoint_pin(org, backup), authority.policy_pin(org, backup)) != pair
                       for backup, pair in observations.items())):
            raise RestoreBlocked("Independent webhook proof changed during transition")
    return len(records)
