"""Minimal S3-compatible private-originals storage adapter for Cloudflare R2 (DISABLED by default).

Design boundaries:
- Disabled by default (`MELPIS_R2_ORIGINALS_ENABLED=false`). PostgreSQL/pgvector
  remains the sole authoritative store for metadata, extracted text, chunks, and embeddings.
- Dedicated credentials (`MELPIS_R2_ORIGINALS_*`) strictly separated from GDPR/backup/journal
  R2 credentials (`R2_BACKUP_*`, `R2_JOURNAL_*`, `BACKUP_*`). Refuses credential reuse.
- EU R2 endpoint validation (`https://<32-hex>.eu.r2.cloudflarestorage.com`).
- Opaque tenant/version/hash keys (`tenants/{org_uuid}/documents/{doc_uuid}/v{rev}/{sha256}`):
  no original filename, no PII, zero public URLs.
- No permanent double-write: DB publication references the object key only after verified upload;
  DB failure requires a later cleanup against confirmed references.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID

_EU_R2_ENDPOINT_RE = re.compile(r"^https://[0-9a-f]{32}\.eu\.r2\.cloudflarestorage\.com$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_OPAQUE_KEY_RE = re.compile(
    r"^tenants/[0-9a-f-]{36}/documents/[0-9a-f-]{36}/v[1-9][0-9]*/[0-9a-f]{64}$"
)


class R2OriginalsError(RuntimeError):
    """Base fail-closed error for private originals storage."""


class R2OriginalsDisabledError(R2OriginalsError):
    """Raised when attempting storage operations while feature is disabled."""


class R2OriginalsAuthzError(R2OriginalsError):
    """Raised on tenant-scope mismatch or invalid key/credentials reuse."""


class R2OriginalsIntegrityError(R2OriginalsError):
    """Raised when retrieved object digest does not match expected SHA-256."""


class S3ClientProtocol(Protocol):
    def put_object(self, *, Bucket: str, Key: str, Body: bytes, Metadata: dict[str, str], IfNoneMatch: str = "*") -> dict[str, Any]: ...
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]: ...
    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]: ...
    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]: ...
    def list_objects_v2(self, *, Bucket: str, Prefix: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class R2OriginalsConfig:
    enabled: bool
    endpoint: str
    bucket: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    region: str = "auto"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> R2OriginalsConfig:
        src = os.environ if env is None else env
        flag = src.get("MELPIS_R2_ORIGINALS_ENABLED", "false").strip().lower()
        if flag not in {"0", "false", "no", "1", "true", "yes"}:
            raise R2OriginalsError("Invalid MELPIS_R2_ORIGINALS_ENABLED")
        enabled = flag in {"1", "true", "yes"}
        endpoint = src.get("MELPIS_R2_ORIGINALS_ENDPOINT", "").strip()
        bucket = src.get("MELPIS_R2_ORIGINALS_BUCKET", "").strip()
        ak = src.get("MELPIS_R2_ORIGINALS_ACCESS_KEY_ID", "").strip()
        sk = src.get("MELPIS_R2_ORIGINALS_SECRET_ACCESS_KEY", "").strip()
        region = src.get("MELPIS_R2_ORIGINALS_REGION", "auto").strip() or "auto"
        cfg = cls(enabled=enabled, endpoint=endpoint, bucket=bucket, access_key_id=ak, secret_access_key=sk, region=region)
        if enabled:
            cfg.validate_isolated_credentials(src)
        return cfg

    def validate_isolated_credentials(self, env: dict[str, str] | None = None) -> None:
        src = os.environ if env is None else env
        if not self.enabled:
            return
        if not _EU_R2_ENDPOINT_RE.fullmatch(self.endpoint):
            raise R2OriginalsError("MELPIS_R2_ORIGINALS_ENDPOINT must be a valid EU R2 S3 endpoint")
        if not self.bucket or len(self.bucket) < 3:
            raise R2OriginalsError("MELPIS_R2_ORIGINALS_BUCKET required")
        if not self.access_key_id or not self.secret_access_key:
            raise R2OriginalsError("Dedicated MELPIS_R2_ORIGINALS credentials required")

        # Refuse reusing GDPR/backup/journal R2 credentials or buckets
        forbidden_ak_vars = ("R2_ACCESS_KEY_ID", "R2_BACKUP_ACCESS_KEY_ID", "R2_JOURNAL_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID")
        forbidden_sk_vars = ("R2_SECRET_ACCESS_KEY", "R2_BACKUP_SECRET_ACCESS_KEY", "R2_JOURNAL_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY")
        forbidden_bucket_vars = ("R2_BUCKET", "R2_BACKUP_BUCKET", "R2_JOURNAL_BUCKET")
        for var in forbidden_ak_vars:
            if src.get(var, "").strip() and src.get(var, "").strip() == self.access_key_id:
                raise R2OriginalsAuthzError(f"Refused credential reuse with {var}")
        for var in forbidden_sk_vars:
            if src.get(var, "").strip() and src.get(var, "").strip() == self.secret_access_key:
                raise R2OriginalsAuthzError(f"Refused secret reuse with {var}")
        for var in forbidden_bucket_vars:
            if src.get(var, "").strip() and src.get(var, "").strip() == self.bucket:
                raise R2OriginalsAuthzError(f"Refused bucket reuse with {var}")


def build_opaque_key(organization_id: str | UUID, document_id: str | UUID, revision: int, sha256_hex: str) -> str:
    org = str(UUID(str(organization_id)))
    doc = str(UUID(str(document_id)))
    if type(revision) is not int or revision < 1:
        raise ValueError("revision must be integer >= 1")
    digest = sha256_hex.strip().lower()
    if not _SHA256_RE.fullmatch(digest):
        raise ValueError("invalid sha256 digest")
    return f"tenants/{org}/documents/{doc}/v{revision}/{digest}"


def parse_and_authorize_key(key: str, *, expected_organization_id: str | UUID) -> dict[str, Any]:
    if not _OPAQUE_KEY_RE.fullmatch(key):
        raise R2OriginalsAuthzError("Malformed opaque storage key")
    parts = key.split("/")
    key_org = parts[1]
    expected_org = str(UUID(str(expected_organization_id)))
    if key_org != expected_org:
        raise R2OriginalsAuthzError("Cross-tenant object access denied")
    return {
        "organization_id": key_org,
        "document_id": parts[3],
        "revision": int(parts[4][1:]),
        "sha256": parts[5],
    }


def published_original_key(row, organization_id, store):
    """Derive the key only from server-owned file evidence, never from client metadata."""
    meta = row.get("metadata") or {}
    if isinstance(meta, str):
        meta = json.loads(meta)
    if meta.get("private_original_v1") is not True:
        return None
    if store is None:
        raise R2OriginalsDisabledError("Cannot retire a stored original without its private store")
    return build_opaque_key(organization_id, row["id"], row["revision"], row["file_sha256"])


class R2PrivateOriginalsStore:
    """Tenant-scoped private originals store (S3-compatible contract, disabled by default)."""

    def __init__(self, config: R2OriginalsConfig, client: S3ClientProtocol | None = None):
        self.config = config
        self._client = client

    def _require_enabled(self) -> S3ClientProtocol:
        if not self.config.enabled:
            raise R2OriginalsDisabledError("R2 private originals storage is disabled by default")
        if self._client is None:
            raise R2OriginalsError("No S3 client configured")
        return self._client

    async def retire_published(self, organization_id, key):
        """Only after a committed deletion/replacement. A failed cleanup requires reconciliation."""
        try:
            await asyncio.to_thread(self.delete_original, organization_id=organization_id, key=key)
        except Exception:
            raise R2OriginalsError("Private original cleanup pending after DB commit") from None

    def put_original_idempotent(
        self,
        *,
        organization_id: str | UUID,
        document_id: str | UUID,
        revision: int,
        payload: bytes,
    ) -> dict[str, Any]:
        client = self._require_enabled()
        if not isinstance(payload, (bytes, bytearray)) or len(payload) == 0:
            raise ValueError("Original payload must be non-empty bytes")
        digest = hashlib.sha256(payload).hexdigest()
        key = build_opaque_key(organization_id, document_id, revision, digest)
        # A conditional PUT avoids a check/write race. S3 returns 412 when
        # another writer already published this key. Verify its bytes on replay.
        try:
            client.put_object(
                Bucket=self.config.bucket,
                Key=key,
                Body=bytes(payload),
                Metadata={
                    "organization_id": str(UUID(str(organization_id))),
                    "document_id": str(UUID(str(document_id))),
                    "revision": str(revision),
                    "sha256": digest,
                    "uploaded_at": datetime.now(timezone.utc).isoformat(),
                },
                IfNoneMatch="*",
            )
        except Exception as exc:
            response = getattr(exc, "response", {}) or {}
            if response.get("Error", {}).get("Code") not in {"412", "PreconditionFailed"}:
                raise
            self.get_original_authorized(organization_id=organization_id, key=key)
            return {"key": key, "sha256": digest, "bytes": len(payload), "idempotent_replay": True}
        return {"key": key, "sha256": digest, "bytes": len(payload), "idempotent_replay": False}

    def get_original_authorized(self, *, organization_id: str | UUID, key: str) -> bytes:
        client = self._require_enabled()
        parsed = parse_and_authorize_key(key, expected_organization_id=organization_id)
        obj = client.get_object(Bucket=self.config.bucket, Key=key)
        body = obj["Body"]
        if hasattr(body, "read"):
            body = body.read()
        actual_sha = hashlib.sha256(body).hexdigest()
        if actual_sha != parsed["sha256"]:
            raise R2OriginalsIntegrityError(f"Integrity mismatch for {key}")
        meta_org = (obj.get("Metadata") or {}).get("organization_id")
        if meta_org != parsed["organization_id"]:
            raise R2OriginalsAuthzError("Object metadata tenant mismatch")
        return bytes(body)

    def delete_original(self, *, organization_id: str | UUID, key: str) -> None:
        client = self._require_enabled()
        parse_and_authorize_key(key, expected_organization_id=organization_id)
        client.delete_object(Bucket=self.config.bucket, Key=key)

    def replace_original_transaction(
        self,
        *,
        organization_id: str | UUID,
        document_id: str | UUID,
        new_revision: int,
        new_payload: bytes,
        old_key: str | None,
        db_commit_fn,
    ) -> dict[str, Any]:
        """Retain uncertain uploads until cleanup with an authoritative DB snapshot."""
        if old_key is not None:
            previous = parse_and_authorize_key(old_key, expected_organization_id=organization_id)
            if previous["document_id"] != str(UUID(str(document_id))) or previous["revision"] >= new_revision:
                raise R2OriginalsAuthzError("Invalid replacement target or revision")
        uploaded = self.put_original_idempotent(
            organization_id=organization_id,
            document_id=document_id,
            revision=new_revision,
            payload=new_payload,
        )
        # A timeout can follow a successful commit. Never delete on an
        # exception: a concurrent retry may have committed the same key.
        db_commit_fn(uploaded["key"], uploaded["sha256"], uploaded["bytes"])
        if old_key and old_key != uploaded["key"]:
            self.delete_original(organization_id=organization_id, key=old_key)
        return uploaded

    def cleanup_orphans(self, *, organization_id: str | UUID, active_keys: set[str]) -> list[str]:
        """Offline maintenance only, with writers drained and all protected keys supplied."""
        client = self._require_enabled()
        org = str(UUID(str(organization_id)))
        for key in active_keys:
            parse_and_authorize_key(key, expected_organization_id=org)
        prefix = f"tenants/{org}/documents/"
        listed = client.list_objects_v2(Bucket=self.config.bucket, Prefix=prefix)
        removed: list[str] = []
        for item in listed.get("Contents", []):
            k = item["Key"]
            if k not in active_keys:
                self.delete_original(organization_id=org, key=k)
                removed.append(k)
        return removed

    def export_tenant_originals(self, *, organization_id: str | UUID, keys: list[str]) -> list[dict[str, Any]]:
        bundle: list[dict[str, Any]] = []
        for k in keys:
            data = self.get_original_authorized(organization_id=organization_id, key=k)
            parsed = parse_and_authorize_key(k, expected_organization_id=organization_id)
            bundle.append({
                "key": k,
                "document_id": parsed["document_id"],
                "revision": parsed["revision"],
                "sha256": parsed["sha256"],
                "bytes": len(data),
                "payload": data,
            })
        return bundle

    def restore_tenant_originals(self, *, organization_id: str | UUID, bundle: list[dict[str, Any]]) -> list[str]:
        # Validate the complete bundle before issuing the first write.
        for item in bundle:
            parse_and_authorize_key(item["key"], expected_organization_id=organization_id)
            digest = hashlib.sha256(item["payload"]).hexdigest()
            if (digest != item["sha256"] or len(item["payload"]) != item["bytes"]
                    or item["key"] != build_opaque_key(organization_id, item["document_id"], item["revision"], digest)):
                raise R2OriginalsIntegrityError("Restore manifest mismatch")
        restored: list[str] = []
        for item in bundle:
            res = self.put_original_idempotent(
                organization_id=organization_id,
                document_id=item["document_id"],
                revision=item["revision"],
                payload=item["payload"],
            )
            if res["sha256"] != item["sha256"]:
                raise R2OriginalsIntegrityError("Restore payload hash mismatch")
            restored.append(res["key"])
        return restored

    def apply_retention_cutoff(
        self,
        *,
        organization_id: str | UUID,
        expired_keys: list[str],
    ) -> list[str]:
        deleted: list[str] = []
        for k in expired_keys:
            self.delete_original(organization_id=organization_id, key=k)
            deleted.append(k)
        return deleted
