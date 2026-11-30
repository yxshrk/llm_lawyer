"""Scoped pgvector retrieval with a cross-encoder rerank.

:func:`retrieve` over-fetches ``top_k * overfetch`` nearest chunks with the
``<=>`` cosine operator, then hands the shortlist to the Voyage cross-encoder
(:func:`rag.reranker.rerank_texts`) to re-score each (query, chunk) pair and
keep the best ``top_k``. Bi-encoder for recall, cross-encoder for precision.

**Scope lives in the SQL.** ``document_id``, ``case_id`` and
``production_type`` are WHERE clauses on the vector query itself, never a
post-filter — a post-filter would both read rows the caller may not see and
silently shrink the top-k.

**One embedding space per comparison.** Chunks record the model that
embedded them. If a scope holds chunks from more than one model (Voyage was
down during some ingest and the OpenAI fallback was used), each partition is
searched with a query vector from its own model, and the cross-encoder — which
scores text, not vectors — ranks the merged shortlist.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer.db.models import Chunk, Document
from llm_lawyer.rag.embeddings import EmbeddingUnavailable, embed_query
from llm_lawyer.rag.reranker import rerank_texts

logger = logging.getLogger(__name__)


@dataclass
class Retrieved:
    chunk_id: UUID
    document_id: UUID
    page: int | None
    ordinal: int
    text: str
    bbox: list[float] | None
    score: float  # cosine similarity within the chunk's embedding model


def _scoped(
    stmt: Select[Any],
    *,
    document_id: UUID | None,
    case_id: UUID | None,
    production_type: str | None,
) -> Select[Any]:
    stmt = stmt.where(Chunk.embedding.is_not(None))
    if document_id is not None:
        stmt = stmt.where(Chunk.document_id == document_id)
    if case_id is not None or production_type is not None:
        stmt = stmt.join(Document, Document.id == Chunk.document_id)
        if case_id is not None:
            stmt = stmt.where(Document.case_id == case_id)
        if production_type is not None:
            stmt = stmt.where(Document.production_type == production_type)
    return stmt


async def retrieve(
    session: AsyncSession,
    query: str,
    top_k: int = 8,
    document_id: UUID | None = None,
    case_id: UUID | None = None,
    production_type: str | None = None,
    use_reranker: bool = True,
    overfetch: int = 4,
) -> list[Retrieved]:
    """Top-``top_k`` chunks for ``query`` within the given scope."""
    scope = {"document_id": document_id, "case_id": case_id, "production_type": production_type}
    models = list(
        (
            await session.execute(
                _scoped(select(Chunk.embedding_model).distinct(), **scope)
            )
        ).scalars()
    )

    fetch_k = top_k * overfetch if use_reranker else top_k
    shortlist: list[Retrieved] = []
    for model in models:
        if model is None:  # vector of unknown provenance — not comparable to anything
            logger.warning("skipping chunks with an untagged embedding in scope %s", scope)
            continue
        try:
            qvec, _ = await embed_query(query, model=model)
        except EmbeddingUnavailable as e:
            logger.warning("skipping chunks embedded with %s: %s", model, e)
            continue
        distance = Chunk.embedding.cosine_distance(qvec).label("distance")
        stmt = (
            _scoped(select(Chunk, distance), **scope)
            .where(Chunk.embedding_model == model)
            .order_by(distance)
            .limit(fetch_k)
        )
        for chunk, dist in (await session.execute(stmt)).all():
            shortlist.append(
                Retrieved(
                    chunk_id=chunk.id,
                    document_id=chunk.document_id,
                    page=chunk.page,
                    ordinal=chunk.ordinal,
                    text=chunk.text,
                    bbox=chunk.bbox,
                    score=float(1.0 - dist),
                )
            )

    # Within one model, cosine order is meaningful; across models it is only
    # a tiebreak until the cross-encoder re-scores everything.
    shortlist.sort(key=lambda r: r.score, reverse=True)
    if not use_reranker or len(shortlist) <= top_k:
        return shortlist[:top_k]
    return await rerank_texts(query, shortlist, get_text=lambda r: r.text, top_k=top_k)
