from functools import lru_cache
import os
import re


def chunk_testo(testo: str, size: int = 500, overlap: int = 50) -> list[str]:
    if type(size) is not int or size < 1 or type(overlap) is not int or not 0 <= overlap < size:
        raise ValueError("Invalid chunk limits")
    if not testo.strip():
        return []
    if os.getenv("MELPIS_AI_REL_ADAPTIVE_CHUNKING", "false").strip().lower() in {"1", "true", "yes", "on"}:
        from src.core.ai_reliability.chunking_v2 import chunk_page_adaptive
        return [art.content for art in chunk_page_adaptive(
            testo, max_chars=size, tokenizer=_local_tokenizer()
        )]

    paragrafi = re.split(r"\n\s*\n", testo)
    chunk_corrente = ""
    chunks: list[str] = []

    for par in paragrafi:
        par = par.strip()
        if not par:
            continue

        if len(chunk_corrente) + len(par) + 1 <= size:
            chunk_corrente = (chunk_corrente + "\n" + par).strip()
        else:
            if chunk_corrente:
                chunks.append(chunk_corrente)
            if len(par) > size:
                parole = par.split()
                chunk_corrente = ""
                for parola in parole:
                    if len(chunk_corrente) + len(parola) + 1 > size:
                        chunks.append(chunk_corrente.strip())
                        chunk_corrente = chunk_corrente.split()[-overlap:] if overlap else []
                        chunk_corrente = " ".join(chunk_corrente) + " " if chunk_corrente else ""
                    chunk_corrente += parola + " "
            else:
                chunk_corrente = par

    if chunk_corrente.strip():
        chunks.append(chunk_corrente.strip())

    # Long tokens and word-based overlap can exceed the configured character
    # budget in the legacy splitter. Bound every result, retaining all text.
    bounded = []
    for chunk in chunks:
        chunk = chunk.strip()
        while len(chunk) > size:
            bounded.append(chunk[:size])
            chunk = chunk[max(1, size - overlap):]
        if chunk:
            bounded.append(chunk)
    return bounded


def _local_tokenizer():
    from pathlib import Path
    from src.core.documenti.embedding_contract import REVISION
    default = (Path.home() / ".cache/huggingface/hub" /
               "models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2/snapshots" / REVISION)
    return _load_tokenizer(os.getenv("MELPIS_EMBEDDING_MODEL_DIR", str(default)))


@lru_cache(maxsize=1)
def _load_tokenizer(root):
    from pathlib import Path
    from tokenizers import Tokenizer
    from src.core.documenti.embedding_assets import digest
    from src.core.documenti.embedding_contract import VOCABULARY_SHA256

    path = Path(root) / "tokenizer.json"
    if digest(path) != VOCABULARY_SHA256:
        raise RuntimeError("embedding_assets_unverified")
    tokenizer = Tokenizer.from_file(str(path))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return tokenizer
