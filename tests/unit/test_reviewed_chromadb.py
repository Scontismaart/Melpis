import importlib
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("reviewed_chromadb", ROOT / "scripts/reviewed_chromadb.py")
reviewed_chromadb = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = reviewed_chromadb
SPEC.loader.exec_module(reviewed_chromadb)


@pytest.fixture
def provenance():
    path = Path(os.getenv("REVIEWED_RUNTIME_MANIFEST", ".runtime/reviewed-dependencies/manifest.json"))
    if not path.is_file() and not os.getenv("CI"):
        pytest.skip("Install the reviewed runtime to exercise its actual wheels")
    return json.loads(path.read_bytes())["chromadb_meteorjson"]


def test_installed_wheels_and_chromadb_http_codec(provenance):
    reviewed_chromadb.verify_chromadb(provenance)
    import meteorjson
    import numpy as np

    payload = {"name": "orari — città", "embedding": np.array([0.25, 0.5], dtype=np.float64)}
    expected = {"name": payload["name"], "embedding": [0.25, 0.5]}
    for module_name, alias in (
        ("chromadb.api.fastapi", "orjson"),
        ("chromadb.api.async_fastapi", "orjson"),
        ("chromadb.api.base_http_client", "json"),
    ):
        codec = getattr(importlib.import_module(module_name), alias)
        assert codec is meteorjson
        assert codec.loads(codec.dumps(payload, option=codec.OPT_SERIALIZE_NUMPY)) == expected


def test_chromadb_retains_local_collection_functionality(provenance):
    reviewed_chromadb.verify_chromadb(provenance)
    import chromadb
    from chromadb.config import Settings

    client = chromadb.EphemeralClient(Settings(anonymized_telemetry=False))
    collection = client.create_collection("melpis-review-meteorjson", embedding_function=None)
    try:
        collection.add(
            ids=["synthetic"],
            embeddings=[[0.25, 0.5]],
            documents=["Apertura: lunedì"],
            metadatas=[{"verified": True}],
        )
        result = collection.query(query_embeddings=[[0.25, 0.5]], n_results=1)
        assert result["ids"] == [["synthetic"]]
        assert result["documents"] == [["Apertura: lunedì"]]
        assert result["metadatas"] == [[{"verified": True}]]
    finally:
        client.delete_collection(collection.name)


def test_verification_rejects_reachable_original_module(provenance, monkeypatch):
    original = reviewed_chromadb.importlib.util.find_spec

    def unexpected_original(name):
        return object() if name == "orjson" else original(name)

    monkeypatch.setattr(reviewed_chromadb.importlib.util, "find_spec", unexpected_original)
    with pytest.raises(ValueError, match="orjson import or compatibility shim"):
        reviewed_chromadb.verify_chromadb(provenance)


def test_verification_rejects_original_distribution_metadata(provenance, monkeypatch):
    original = reviewed_chromadb.metadata.distribution

    def unexpected_original(name):
        return object() if name == "orjson" else original(name)

    monkeypatch.setattr(reviewed_chromadb.metadata, "distribution", unexpected_original)
    with pytest.raises(ValueError, match="Unapproved JSON package"):
        reviewed_chromadb.verify_chromadb(provenance)


def test_tampered_provenance_fails_before_install_checks():
    with pytest.raises(ValueError, match="provenance digest differs"):
        reviewed_chromadb.verify_chromadb({"derived_sha256": "wrong"})


def test_derivation_rejects_unknown_chromadb_imports():
    files = {path: old for path, (old, _) in reviewed_chromadb._REPLACEMENTS.items()}
    files["chromadb/new.py"] = b"from orjson import loads\n"
    with pytest.raises(ValueError, match="Unreviewed ChromaDB orjson import"):
        reviewed_chromadb._rebuild_chromadb(files)
