"""Shared indexing path for every document source (uploads and emails).

    chunks → contextualise (one LLM call per document) → embed → persist

Split into two steps so callers control the transaction boundary:
:func:`prepare_chunks` does the slow external work (LLM + embedding API) with
no database writes, and :func:`persist_chunks` writes the rows — vectors
tagged with the model that produced them — and the lexical ``tsvector``
inside the caller's transaction.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer.db.models import Chunk as ChunkRow
from llm_lawyer.rag import contextualizer
from llm_lawyer.rag.chunker import Chunk
from llm_lawyer.rag.embeddings import Embeddings, embed_documents

# Context is weighted above body text so a short chunk ("the package is
# ready") is still found by who sent it and what it is about.
_TSVECTOR_SQL = text(
    "UPDATE chunks SET ts = "
    "setweight(to_tsvector('english', coalesce(context, '')), 'A') || "
    "setweight(to_tsvector('english', coalesce(text, '')), 'B') "
    "WHERE document_id = :document_id"
)


@dataclass
class PreparedChunks:
    chunks: list[Chunk]
    contexts: dict[int, str]
    embeddings: Embeddings


async def prepare_chunks(title: str, full_text: str, chunks: list[Chunk]) -> PreparedChunks:
    """Generate situating contexts and embeddings. No database access.

    Contextualisation degrades to nothing on failure (raw chunks are embedded);
    an embedding failure propagates — a document without vectors can't be
    retrieved, so the caller should reject the ingest.
    """
    contexts = await contextualizer.generate_contexts(
        document_title=title,
        document_text=full_text,
        chunks=[(c.ordinal, c.text) for c in chunks],
    )
    embed_inputs = contextualizer.apply_contexts([c.text for c in chunks], contexts)
    return PreparedChunks(chunks, contexts, await embed_documents(embed_inputs))


async def persist_chunks(
    session: AsyncSession, document_id: uuid.UUID, prepared: PreparedChunks
) -> None:
    """Add chunk rows and populate their tsvector. Does not commit."""
    for c, vector in zip(prepared.chunks, prepared.embeddings.vectors, strict=True):
        session.add(
            ChunkRow(
                document_id=document_id,
                page=c.page,
                ordinal=c.ordinal,
                text=c.text,
                context=prepared.contexts.get(c.ordinal),
                bbox=c.bbox,
                embedding=vector,
                embedding_model=prepared.embeddings.model,
                token_count=c.token_count,
            )
        )
    await session.flush()
    await session.execute(_TSVECTOR_SQL, {"document_id": document_id})
