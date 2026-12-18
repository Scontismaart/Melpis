"""Activity 4 — Offline S3-compatible contract tests for R2PrivateOriginalsStore.

NOTE: These tests validate the local S3-compatible storage contract via an in-memory
stub SDK. Authentic Cloudflare R2 provisioning, EU jurisdiction residency, bucket
policy, lifecycle retention, and real restore belong to real-infrastructure commissioning (#97).
"""

from __future__ import annotations

import hashlib
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.documenti.r2_originals import (
    R2OriginalsAuthzError,
    R2OriginalsConfig,
    R2OriginalsDisabledError,
    R2OriginalsError,
    R2OriginalsIntegrityError,
    R2PrivateOriginalsStore,
    build_opaque_key,
)


class _StubS3Client:
    def __init__(self):
        self.objects: dict[tuple[str, str], dict] = {}
        self.put_calls = 0

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, Metadata: dict[str, str], IfNoneMatch: str = "*"):
        if IfNoneMatch == "*" and (Bucket, Key) in self.objects:
            failure = RuntimeError("object already exists")
            failure.response = {"Error": {"Code": "PreconditionFailed"}}
            raise failure
        self.put_calls += 1
        self.objects[(Bucket, Key)] = {"Body": bytes(Body), "Metadata": dict(Metadata)}
        return {"ETag": hashlib.md5(Body).hexdigest()}

    def head_object(self, *, Bucket: str, Key: str):
        if (Bucket, Key) not in self.objects:
            raise KeyError(Key)
        return {"Metadata": dict(self.objects[(Bucket, Key)]["Metadata"])}

    def get_object(self, *, Bucket: str, Key: str):
        if (Bucket, Key) not in self.objects:
            raise KeyError(Key)
        entry = self.objects[(Bucket, Key)]
        return {"Body": entry["Body"], "Metadata": dict(entry["Metadata"])}

    def delete_object(self, *, Bucket: str, Key: str):
        self.objects.pop((Bucket, Key), None)
        return {}

    def list_objects_v2(self, *, Bucket: str, Prefix: str):
        contents = [
            {"Key": k} for (b, k) in sorted(self.objects.keys())
            if b == Bucket and k.startswith(Prefix)
        ]
        return {"Contents": contents}


def _valid_env() -> dict[str, str]:
    return {
        "MELPIS_R2_ORIGINALS_ENABLED": "true",
        "MELPIS_R2_ORIGINALS_ENDPOINT": "https://0123456789abcdef0123456789abcdef.eu.r2.cloudflarestorage.com",
        "MELPIS_R2_ORIGINALS_BUCKET": "melpis-originals-eu-private",
        "MELPIS_R2_ORIGINALS_ACCESS_KEY_ID": "originals-only-ak",
        "MELPIS_R2_ORIGINALS_SECRET_ACCESS_KEY": "originals-only-sk",
        "R2_BACKUP_ACCESS_KEY_ID": "backup-separate-ak",
        "R2_BACKUP_SECRET_ACCESS_KEY": "backup-separate-sk",
        "R2_BACKUP_BUCKET": "melpis-backups-eu",
    }


def test_disabled_by_default_and_refuses_backup_or_non_eu_config():
    cfg_default = R2OriginalsConfig.from_env({})
    assert cfg_default.enabled is False
    store = R2PrivateOriginalsStore(cfg_default, _StubS3Client())
    with pytest.raises(R2OriginalsDisabledError):
        store.put_original_idempotent(
            organization_id=uuid.uuid4(), document_id=uuid.uuid4(), revision=1, payload=b"pdf-bytes"
        )

    # Non-EU endpoint refused
    bad_ep = _valid_env()
    bad_ep["MELPIS_R2_ORIGINALS_ENDPOINT"] = "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"
    with pytest.raises(R2OriginalsError, match="EU R2"):
        R2OriginalsConfig.from_env(bad_ep)

    # Credential reuse with GDPR/backup refused
    reuse = _valid_env()
    reuse["MELPIS_R2_ORIGINALS_ACCESS_KEY_ID"] = reuse["R2_BACKUP_ACCESS_KEY_ID"]
    with pytest.raises(R2OriginalsAuthzError, match="credential reuse"):
        R2OriginalsConfig.from_env(reuse)

    # Bucket reuse with backup refused
    reuse_bucket = _valid_env()
    reuse_bucket["MELPIS_R2_ORIGINALS_BUCKET"] = reuse_bucket["R2_BACKUP_BUCKET"]
    with pytest.raises(R2OriginalsAuthzError, match="bucket reuse"):
        R2OriginalsConfig.from_env(reuse_bucket)


def test_full_s3_contract_lifecycle_authz_integrity_replacement_orphans_export_retention_restore():
    cfg = R2OriginalsConfig.from_env(_valid_env())
    stub = _StubS3Client()
    store = R2PrivateOriginalsStore(cfg, stub)

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    doc_1 = uuid.uuid4()
    v1_bytes = b"%PDF-1.4 tenant-a-v1-listino"
    v2_bytes = b"%PDF-1.4 tenant-a-v2-listino-aggiornato"

    # 1. Opaque key has no PII/filename and upload is idempotent
    u1 = store.put_original_idempotent(organization_id=org_a, document_id=doc_1, revision=1, payload=v1_bytes)
    assert u1["idempotent_replay"] is False
    assert "listino" not in u1["key"]
    assert u1["key"] == build_opaque_key(org_a, doc_1, 1, hashlib.sha256(v1_bytes).hexdigest())

    u1_replay = store.put_original_idempotent(organization_id=org_a, document_id=doc_1, revision=1, payload=v1_bytes)
    assert u1_replay["idempotent_replay"] is True
    assert stub.put_calls == 1

    # 2. Authorized read succeeds for owner tenant, denied for cross-tenant
    assert store.get_original_authorized(organization_id=org_a, key=u1["key"]) == v1_bytes
    with pytest.raises(R2OriginalsAuthzError, match="Cross-tenant"):
        store.get_original_authorized(organization_id=org_b, key=u1["key"])

    # 3. Corrupted bytes detected by SHA-256 integrity check
    stub.objects[(cfg.bucket, u1["key"])]["Body"] = b"corrupted"
    with pytest.raises(R2OriginalsIntegrityError):
        store.put_original_idempotent(organization_id=org_a, document_id=doc_1, revision=1, payload=v1_bytes)
    with pytest.raises(R2OriginalsIntegrityError):
        store.get_original_authorized(organization_id=org_a, key=u1["key"])
    stub.objects[(cfg.bucket, u1["key"])]["Body"] = v1_bytes

    # 4. DB failure can be ambiguous. Only clean up after confirming v1 is current.
    def _failing_db_commit(*_args):
        raise RuntimeError("simulated DB failure")

    with pytest.raises(RuntimeError, match="simulated DB failure"):
        store.replace_original_transaction(
            organization_id=org_a, document_id=doc_1, new_revision=2, new_payload=v2_bytes,
            old_key=u1["key"], db_commit_fn=_failing_db_commit,
        )
    assert len(stub.objects) == 2
    assert len(store.cleanup_orphans(organization_id=org_a, active_keys={u1["key"]})) == 1
    assert len(stub.objects) == 1
    assert (cfg.bucket, u1["key"]) in stub.objects

    # 5. Successful replacement commits DB and removes superseded v1
    committed = []
    u2 = store.replace_original_transaction(
        organization_id=org_a, document_id=doc_1, new_revision=2, new_payload=v2_bytes,
        old_key=u1["key"], db_commit_fn=lambda k, s, n: committed.append((k, s, n)),
    )
    assert len(committed) == 1
    assert (cfg.bucket, u1["key"]) not in stub.objects
    assert (cfg.bucket, u2["key"]) in stub.objects

    # 6. Orphan cleanup deletes unreferenced objects scoped to tenant only
    orphan = store.put_original_idempotent(organization_id=org_a, document_id=uuid.uuid4(), revision=1, payload=b"orphan")
    removed = store.cleanup_orphans(organization_id=org_a, active_keys={u2["key"]})
    assert removed == [orphan["key"]]

    # 7. Export, retention delete, and verified restore
    bundle = store.export_tenant_originals(organization_id=org_a, keys=[u2["key"]])
    assert len(bundle) == 1 and bundle[0]["payload"] == v2_bytes
    deleted = store.apply_retention_cutoff(organization_id=org_a, expired_keys=[u2["key"]])
    assert deleted == [u2["key"]]
    assert (cfg.bucket, u2["key"]) not in stub.objects

    with pytest.raises(R2OriginalsAuthzError):
        store.restore_tenant_originals(organization_id=org_b, bundle=bundle)
    with pytest.raises(R2OriginalsIntegrityError):
        store.restore_tenant_originals(organization_id=org_a, bundle=[*bundle, dict(bundle[0], payload=b"tampered")])
    assert not stub.objects

    restored = store.restore_tenant_originals(organization_id=org_a, bundle=bundle)
    assert restored == [u2["key"]]
    assert store.get_original_authorized(organization_id=org_a, key=u2["key"]) == v2_bytes


@pytest.mark.parametrize("suffix", ["ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET"])
def test_refuse_backup_script_environment_reuse(suffix):
    env = _valid_env()
    env["R2_" + suffix] = env["MELPIS_R2_ORIGINALS_" + suffix]
    with pytest.raises(R2OriginalsAuthzError):
        R2OriginalsConfig.from_env(env)


def test_replacement_validates_old_key_before_any_writes():
    cfg = R2OriginalsConfig.from_env(_valid_env())
    assert cfg.secret_access_key not in repr(cfg) and cfg.access_key_id not in repr(cfg)
    stub = _StubS3Client()
    store = R2PrivateOriginalsStore(cfg, stub)
    org, doc = uuid.uuid4(), uuid.uuid4()
    for owner, target, revision in [(uuid.uuid4(), doc, 1), (org, uuid.uuid4(), 1), (org, doc, 3)]:
        with pytest.raises(R2OriginalsAuthzError):
            store.replace_original_transaction(
                organization_id=org, document_id=doc, new_revision=2, new_payload=b"test",
                old_key=build_opaque_key(owner, target, revision, "0" * 64),
                db_commit_fn=lambda *_: pytest.fail("unexpected write"),
            )
    assert not stub.objects


@pytest.mark.asyncio
async def test_offline_document_pipeline_requires_injection_and_commits_before_cleanup(monkeypatch):
    from src.core.db.repositories.document_repo import DocumentRepository
    from src.core.documenti import indexing

    for key, value in _valid_env().items():
        monkeypatch.setenv(key, value)
    pool, client = MagicMock(), _StubS3Client()
    with pytest.raises(R2OriginalsError, match="commissioned"):
        DocumentRepository(pool)
    repo = DocumentRepository(pool, originals_client=client)
    org, doc = uuid.uuid4(), uuid.uuid4()
    current = {"id": doc, "revision": 0}
    monkeypatch.setattr(indexing, "rag_access", AsyncMock(return_value=True))
    monkeypatch.setattr(indexing, "extract_local", AsyncMock(return_value={
        "page_texts": ["test document"], "pages": 1, "ocr_pages": 0,
    }))
    repo.begin_index = AsyncMock(return_value={"status": "claimed", "document": current, "token": "t", "fence": 1})
    repo.fail_index = AsyncMock()
    for rev, payload in enumerate((b"first", b"second"), 1):
        digest = hashlib.sha256(payload).hexdigest()
        key = build_opaque_key(org, doc, rev, digest)

        async def publish(*args):
            assert args[-1]["private_original_v1"] is True
            assert len(client.objects) == rev
            assert client.objects[(repo.originals_store.config.bucket, key)]["Body"] == payload
            current.update(metadata=args[-1], revision=rev, file_sha256=digest)
            return dict(current)

        repo.publish_index = publish
        await indexing.index_content(repo, org, "sample.pdf", file_content=payload,
                                     metadata={"private_original_v1": False},
                                     embedding_fn=lambda chunks, tipo: [[0.0] * 384 for _ in chunks])
        assert len(client.objects) == 1

    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=AsyncMock())
    pool.acquire.return_value.__aenter__.return_value = conn
    conn.fetchrow.side_effect = [{"id": org}, current]
    assert await repo.delete_document(org, doc) == 1
    assert not client.objects
