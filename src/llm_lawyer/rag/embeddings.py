"""Embedding provider: Voyage ``voyage-law-2`` with an OpenAI fallback.

Primary is Voyage's legal-domain model (1024-d). If Voyage fails, a shared
circuit breaker (:data:`_voyage_skip_until`) routes calls to OpenAI
``text-embedding-3-small`` requested at the same width (``dimensions=1024``)
so it fits the same pgvector column. The breaker is also consulted by
:mod:`llm_lawyer.rag.reranker`, so one Voyage outage silences both paths.

**Vectors from different models are never compared.** Equal width does not
mean a shared space — cosine similarity between a voyage-law-2 vector and an
OpenAI vector is meaningless. So every embedding call reports which model
produced it (:class:`Embeddings`), ingest stores that name on each chunk
(``chunks.embedding_model``), and queries are embedded with the *same* model
as the chunks they're compared against (``embed_query(..., model=...)``).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from functools import lru_cache

import voyageai
from openai import OpenAI

from llm_lawyer.config import get_settings

logger = logging.getLogger(__name__)

# Circuit breaker: once Voyage fails, skip it entirely for this long before
# retrying. Stops the log filling with one warning per embed call.
_VOYAGE_COOLDOWN_SECONDS = 300
_VOYAGE_BATCH = 64
_voyage_skip_until: float = 0.0


class EmbeddingUnavailable(RuntimeError):
    """No provider could embed with the requested model."""


@dataclass(frozen=True)
class Embeddings:
    vectors: list[list[float]]
    model: str


@lru_cache
def _voyage() -> voyageai.Client:
    return voyageai.Client(api_key=get_settings().voyage_api_key)


@lru_cache
def _openai() -> OpenAI:
    return OpenAI(api_key=get_settings().openai_api_key)


def _voyage_on_cooldown() -> bool:
    """Shared with the reranker so one outage silences both Voyage paths."""
    return time.time() < _voyage_skip_until


def _trip_breaker() -> None:
    global _voyage_skip_until
    _voyage_skip_until = time.time() + _VOYAGE_COOLDOWN_SECONDS


def _embed_voyage(texts: list[str], input_type: str) -> list[list[float]]:
    s = get_settings()
    out: list[list[float]] = []
    for i in range(0, len(texts), _VOYAGE_BATCH):
        res = _voyage().embed(
            texts[i : i + _VOYAGE_BATCH], model=s.voyage_model, input_type=input_type
        )
        out.extend(res.embeddings)
    return out


def _embed_openai(texts: list[str]) -> list[list[float]]:
    s = get_settings()
    res = _openai().embeddings.create(
        model=s.openai_embedding_model, input=texts, dimensions=s.embedding_dim
    )
    return [d.embedding for d in res.data]


def _embed_pinned(texts: list[str], input_type: str, model: str) -> Embeddings:
    """Embed with exactly ``model`` — no cross-model fallback."""
    s = get_settings()
    if model == s.voyage_model:
        if not s.voyage_api_key or _voyage_on_cooldown():
            raise EmbeddingUnavailable(f"{model} is unavailable (no key or circuit open)")
        try:
            return Embeddings(_embed_voyage(texts, input_type), model)
        except Exception as e:
            _trip_breaker()
            raise EmbeddingUnavailable(f"{model} failed: {type(e).__name__}") from e
    if model == s.openai_embedding_model:
        if not s.openai_api_key:
            raise EmbeddingUnavailable(f"{model} is unavailable (no OPENAI_API_KEY)")
        try:
            return Embeddings(_embed_openai(texts), model)
        except Exception as e:
            raise EmbeddingUnavailable(f"{model} failed: {type(e).__name__}") from e
    raise EmbeddingUnavailable(f"unknown embedding model {model!r}")


def _embed_sync(texts: list[str], input_type: str, model: str | None) -> Embeddings:
    s = get_settings()
    if not texts:
        return Embeddings([], model or s.voyage_model)
    if model is not None:
        return _embed_pinned(texts, input_type, model)

    if s.voyage_api_key and not _voyage_on_cooldown():
        try:
            return Embeddings(_embed_voyage(texts, input_type), s.voyage_model)
        except Exception as e:
            _trip_breaker()
            logger.warning(
                "Voyage embed failed (%s); using %s for the next %ds",
                type(e).__name__, s.openai_embedding_model, _VOYAGE_COOLDOWN_SECONDS,
            )
    if not s.openai_api_key:
        raise EmbeddingUnavailable("Voyage unavailable and no OPENAI_API_KEY for fallback")
    return Embeddings(_embed_openai(texts), s.openai_embedding_model)


async def embed_documents(texts: list[str], *, model: str | None = None) -> Embeddings:
    """Batch-embed texts for storage. All vectors in one call share a model."""
    return await asyncio.to_thread(_embed_sync, texts, "document", model)


async def embed_queries(texts: list[str], *, model: str | None = None) -> Embeddings:
    """Batch-embed search queries (Voyage embeds queries and documents
    asymmetrically). Pass ``model`` to match the chunks being searched."""
    return await asyncio.to_thread(_embed_sync, texts, "query", model)


async def embed_query(text: str, *, model: str | None = None) -> tuple[list[float], str]:
    """Embed a query. Pass ``model`` to match the chunks being searched."""
    res = await asyncio.to_thread(_embed_sync, [text], "query", model)
    return res.vectors[0], res.model
