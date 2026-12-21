"""
rag_context.py
--------------
Retrieval RAG org-scoped condiviso tra i path che alimentano il responder:
la preview del wizard onboarding e il flusso WhatsApp reale. Produce il
testo di contesto da iniettare nel prompt (parametro `contesto_documenti`
di genera_risposta_async) e i chunk strutturati che il guardrail post-LLM
usa per verificare il grounding dei prezzi (task 12).

Mai bloccante per il path di produzione: su errore O timeout restituisce
contesto vuoto, cosi' un retrieval lento o rotto non lascia mai un
messaggio cliente appeso. Il filtro per organization_id vive nella query
SQL (`WHERE ... organization_id = $1`), quindi il contesto di un tenant non
puo' contenere chunk di un altro.
"""

import asyncio
import logging
from dataclasses import dataclass, field

from src.core.ai_reliability.flags import _env_bool
from src.core.documenti.embeddings import vettorizza
from src.core.documenti.embeddings import vettorizza as _production_embedding
from src.core.documenti.access import rag_access

logger = logging.getLogger(__name__)

DEFAULT_K = 3
DEFAULT_TIMEOUT = 3.0


@dataclass(frozen=True)
class ContestoDocumenti:
    """Esito del retrieval: `testo` e' la forma per il prompt (blocchi
    '-- nome --' concatenati), `chunks` la lista strutturata restituita da
    search_similar (content, metadata, document_name, ...) per i guardrail.
    Falsy quando non c'e' contesto (nessun chunk)."""

    testo: str = ""
    chunks: list[dict] = field(default_factory=list)
    knowledge_epoch: int | None = None
    reason: str = "no_sources"

    def __bool__(self) -> bool:
        return bool(self.chunks)


async def recupera_contesto_documenti(
    organization_id: str,
    testo: str,
    repo,
    k: int = DEFAULT_K,
    timeout: float = DEFAULT_TIMEOUT,
    q_emb: list[float] | None = None,
) -> ContestoDocumenti:
    """Recupera i k chunk piu' simili a `testo` tra i documenti dell'org e
    li formatta per il prompt. Restituisce ContestoDocumenti vuoto se non
    ci sono risultati, in caso di errore o se il retrieval sfora `timeout`
    secondi. `q_emb` permette di riusare un embedding gia' calcolato dal
    chiamante (es. cache FAQ): se assente viene calcolato qui."""
    try:
        async with asyncio.timeout(timeout):
            if not isinstance(testo, str) or not testo.strip() or len(testo) > 12000 or type(k) is not int or not 1 <= k <= 20:
                return ContestoDocumenti(reason="invalid_query")
            if not await rag_access(repo, organization_id):
                return ContestoDocumenti(reason="not_authorized")
            documents = getattr(repo, "doc_repo", repo)
            epoch = await documents.knowledge_version(organization_id)
            if q_emb is None:
                if vettorizza is not _production_embedding:
                    q_emb = (await asyncio.to_thread(vettorizza, [testo], tipo="query"))[0]
                else:
                    from src.core.documenti.isolated import embed_local
                    q_emb = (await embed_local([testo], tipo="query", timeout=timeout,
                                               organization_id=str(organization_id)))[0]
            v2_runtime = _env_bool("MELPIS_AI_REL_RUNTIME_V2")
            if v2_runtime:
                from src.core.ai_reliability.hybrid_retrieval import _code_matches_chunk, extract_explicit_codes
                codes = extract_explicit_codes(testo)
            else:
                codes = []
            if codes:
                # Do not silently drop a second tariff or substitute a nearby code.
                risultati = await documents.search_similar(organization_id, q_emb, 9, exact_codes=codes)
                if len(risultati) > 8 or not risultati:
                    return ContestoDocumenti(reason="unresolved_code")
                # Every explicitly requested code must match at least one returned chunk.
                if any(
                    not any(_code_matches_chunk(code, str(row.get("content") or "")) for row in risultati)
                    for code in codes
                ):
                    return ContestoDocumenti(reason="unresolved_code")
            else:
                risultati = await repo.search_similar(organization_id, q_emb, k)
                if v2_runtime:
                    from src.core.ai_reliability.fact_contract import classify_multilingual_request

                    request = classify_multilingual_request(testo, language="it")
                    if "hours" in request.sub_intents and len(request.resolved_dates) == 1:
                        # Vector similarity can prefer the adjacent holiday. Include
                        # all exact-day matches under the same tenant and epoch.
                        dated = await documents.search_similar(
                            organization_id, q_emb, 9, exact_codes=request.resolved_dates
                        )
                        if len(dated) > 8:
                            return ContestoDocumenti(reason="ambiguous_date")
                        from src.core.ai_reliability.fact_contract import extract_verified_facts_from_chunks

                        # A single-day hours request needs no neighbouring holiday,
                        # regular schedule, or unrelated promotional context.
                        exact_window = request.sub_intents == ("hours",) and any(
                            f.attribute == "hours" and f.subject == request.resolved_dates[0] and not f.expired
                            for f in extract_verified_facts_from_chunks(str(organization_id), dated)
                        )
                        risultati = dated if exact_window else dated + [r for r in risultati if r not in dated]
            if risultati:
                # Legacy adapters can omit the tenant field, but never accept
                # a mismatched tenant or unreviewed OCR, even with V2 off.
                if any(str(row.get("organization_id", None if v2_runtime else organization_id))
                       != str(organization_id) for row in risultati):
                    return ContestoDocumenti(reason="source_review_required")
                # Drop unverified OCR chunks when independent verified sources exist,
                # so one uncertain scan cannot poison unrelated verified records.
                verified_rows = [
                    row for row in risultati
                    if (row.get("metadata") or {}).get("ocr_review_required", False) is False
                ]
                if len(verified_rows) != len(risultati):
                    if not verified_rows:
                        return ContestoDocumenti(reason="source_review_required")
                    if codes and any(
                        not any(_code_matches_chunk(code, str(row.get("content") or "")) for row in verified_rows)
                        for code in codes
                    ):
                        return ContestoDocumenti(reason="source_review_required")
                    risultati = verified_rows
            if await documents.knowledge_version(organization_id) != epoch:
                return ContestoDocumenti(reason="knowledge_changed")
    except Exception as e:
        logger.warning("rag_context=unavailable organization_id=%s error_type=%s", organization_id, type(e).__name__)
        return ContestoDocumenti(reason="unavailable")

    if not risultati:
        return ContestoDocumenti(knowledge_epoch=epoch)

    from src.core.documenti.priorita import get_priorita_num

    def _priorita_sort_key(item):
        meta = item.get("metadata") or {}
        tipo = meta.get("tipo") or item.get("tipo") or ""
        # 1: dati_struttura, 2: faq, 3: documento/upload, 4: web
        p_num = get_priorita_num(tipo)
        dist = item.get("distance", 0.0)
        return (p_num, dist)

    risultati_ordinati = sorted(risultati, key=_priorita_sort_key)

    blocchi = []
    for r in risultati_ordinati:
        nome = (
            r.get("document_name")
            or (r.get("metadata") or {}).get("fonte")
            or "documento"
        )
        blocchi.append(f"-- {nome} --\n{r['content']}")
    return ContestoDocumenti(testo="\n\n".join(blocchi), chunks=risultati_ordinati,
                             knowledge_epoch=epoch, reason="verified")


async def require_current_context(context, repo, organization_id):
    """Reject stale evidence before a provider call and before exposing its result."""
    if not context.chunks:
        return
    from src.core.billing.suspension import AIGenerationBlocked
    try:
        documents = getattr(repo, "doc_repo", repo)
        async with asyncio.timeout(DEFAULT_TIMEOUT):
            valid = (type(context.knowledge_epoch) is int
                     and await rag_access(repo, organization_id)
                     and await documents.knowledge_version(organization_id) == context.knowledge_epoch)
    except Exception:
        valid = False
    if not valid:
        raise AIGenerationBlocked("Knowledge sources changed or are unavailable")
