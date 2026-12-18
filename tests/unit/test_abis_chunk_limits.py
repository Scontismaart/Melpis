from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.ai_reliability.chunking_v2 import chunk_page_adaptive
from src.core.documenti.chunking import chunk_testo
from src.core.documenti.isolated import _build_child_env


def test_repeated_long_windows_keep_tail_and_multiplicity(monkeypatch):
    monkeypatch.setenv("MELPIS_AI_REL_ADAPTIVE_CHUNKING", "1")
    monkeypatch.setattr("src.core.documenti.chunking._local_tokenizer", lambda: None)
    text = "X" * 1531 + "TAIL"
    pieces = chunk_testo(text)
    assert "".join(pieces) == text
    assert max(map(len, pieces)) <= 500


def test_token_and_character_limits_for_oversized_header():
    class Tokenizer:
        def encode(self, text):
            return type("Encoding", (), {"ids": range(len(text)+2)})
    text = "H" * 720 + " | header\nAB | " + "x" * 900 + " | 35.00 EUR"
    chunks = chunk_page_adaptive(text, tokenizer=Tokenizer(), page_number=3)
    assert all(c.page == 3 and c.token_count <= 128 and c.char_count <= 500 for c in chunks)
    assert sum(c.content.count("H") for c in chunks) == 720
    assert sum(c.content.count("x") for c in chunks) == 900
    assert "35.00 EUR" in chunks[-1].content


def test_worker_environment_does_not_pass_arbitrary_flag_secrets(monkeypatch):
    monkeypatch.setenv("MELPIS_AI_REL_STRIP_EXTRACT_ENV", "1")
    monkeypatch.setenv("MELPIS_AI_REL_PROVIDER_SECRET", "synthetic")
    monkeypatch.setenv("HF_HOME", "/tmp/local")
    child = _build_child_env("extract")
    assert "MELPIS_AI_REL_PROVIDER_SECRET" not in child
    assert child["HF_HOME"] == "/tmp/local"


@pytest.mark.asyncio
async def test_search_propagates_database_scope(monkeypatch):
    from src.core.db.repositories import document_repo
    monkeypatch.setattr("src.core.documenti.access.rag_access", AsyncMock(return_value=True))
    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.fetch = AsyncMock(return_value=[{"organization_id": "org"}])
    repo = document_repo.DocumentRepository(pool)
    assert await repo.search_similar("org", [1]) == [{"organization_id": "org"}]
    sql = conn.fetch.await_args.args[0]
    assert "dc.organization_id" in sql.split("FROM")[0]
    assert "d.organization_id = $1" in sql and "dc.organization_id = $1" in sql
