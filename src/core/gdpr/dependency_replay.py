"""Private, authenticated authority for replaying existing provider facts."""

import json
import re
from datetime import datetime
from uuid import UUID

from src.core.gdpr.restore_checkpoint import RestoreBlocked


def validate_dependency_authority(org, record):
    """Check the exact v5 record shape without interpreting provider data."""
    def require_uuid(value):
        if type(value) is not str or not UUID(value).int or str(UUID(value)) != value:
            raise ValueError

    def require_date(value):
        if type(value) is not str or len(value) > 40:
            raise ValueError
        result = datetime.fromisoformat(value)
        if result.utcoffset() is None:
            raise ValueError
        return result

    def require_digest(value):
        if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError

    common = {"receipt_id", "approved_at", "valid_until", "revoked_at", "decision_sha256"}
    extra = {
        "calendar": ("verification_receipt_id", "verification_sha256"),
        "stripe_deposit": ("approval_id", "fact_sha256"),
    }
    if (type(record) is not dict or record.get("organization_id") != str(org)
            or not 3 <= len(record) <= 4
            or not set(record) <= {"organization_id", "booking_id", *extra}):
        raise ValueError
    require_uuid(record.get("booking_id"))
    for provider, (identity, digest) in extra.items():
        if provider not in record:
            continue
        decision = record[provider]
        if type(decision) is not dict or set(decision) != common | {identity, digest}:
            raise ValueError
        require_uuid(decision["receipt_id"])
        require_uuid(decision[identity])
        require_digest(decision["decision_sha256"])
        require_digest(decision[digest])
        approved = require_date(decision["approved_at"])
        if (require_date(decision["valid_until"]) <= approved
                or (decision["revoked_at"] is not None and require_date(decision["revoked_at"]) < approved)):
            raise ValueError
    return record


async def capture_dependency_authority(conn, org, ordinary):
    """Capture current decisions for the exact dependency-bearing plans being published."""
    records = []
    for plan in ordinary:
        dependencies = plan.get("dependencies")
        if not dependencies:
            continue
        raw = await conn.fetchval("SELECT public.ordinary_booking_dependency_authority($1,$2)",
                                  org, UUID(plan["booking_id"]))
        try:
            checked = validate_dependency_authority(org, json.loads(raw) if isinstance(raw, str) else raw)
            if set(checked) != {"organization_id", "booking_id", *dependencies}:
                raise ValueError
        except (TypeError, ValueError):
            raise RestoreBlocked("Current booking dependency authority is incomplete") from None
        records.append(checked)
    return records


def retains_dependency_authority(previous, current):
    """Keep the same original facts through signed decision changes."""
    if current is None or set(previous) != set(current):
        return False
    if any(previous[key] != current[key] for key in ("organization_id", "booking_id")):
        return False
    fact_fields = {
        "calendar": ("verification_receipt_id", "verification_sha256"),
        "stripe_deposit": ("receipt_id", "fact_sha256"),
    }
    decision_ids = {"calendar": "receipt_id", "stripe_deposit": "approval_id"}
    for provider in previous.keys() & fact_fields.keys():
        old, new = previous[provider], current[provider]
        if any(old[key] != new[key] for key in fact_fields[provider]):
            return False
        if old == new:
            continue
        identity = decision_ids[provider]
        if old[identity] == new[identity]:
            if (old["revoked_at"] is not None or new["revoked_at"] is None
                    or old["decision_sha256"] == new["decision_sha256"]
                    or any(old[key] != new[key] for key in ("approved_at", "valid_until"))):
                return False
        elif (datetime.fromisoformat(new["approved_at"]) <= datetime.fromisoformat(old["approved_at"])
              or old["decision_sha256"] == new["decision_sha256"]):
            return False
    return True
