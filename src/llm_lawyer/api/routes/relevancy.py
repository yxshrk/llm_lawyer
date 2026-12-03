"""Relevancy filtering (PRD §4.4).

For each document in a case:
  1. Build a case query from the Case Context Memo (case_summary + key_legal_issues + custom_rules).
  2. Embed it once via Voyage.
  3. For each document's chunks, compute cosine similarity with pgvector.
  4. Aggregate to a doc-score (max-k mean of top chunks).
  5. Thresholds classify the doc RELEVANT / UNCERTAIN / IRRELEVANT.
  6. UNCERTAIN docs get a short LLM reasoning pass with top chunks + case memory.
  7. Persist on the document row and log to the audit trail.

Streams NDJSON so the frontend can render per-doc progress live.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer import audit
from llm_lawyer.config import get_settings
from llm_lawyer.db.models import Chunk, Document, Memory
from llm_lawyer.db.session import new_session
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.llm.structured import extract_json
from llm_lawyer.rag.embeddings import EmbeddingUnavailable, embed_query
from llm_lawyer.rag.reranker import rerank_texts

logger = logging.getLogger(__name__)
router = APIRouter(tags=["relevancy"])


# Which memory kinds feed the "case query" vector for relevancy.
#
# Lesson learned: concatenating long memory (case_summary + rules + issues)
# produced a giant query vector that cosine-collapsed against short chunks
# → every doc scored 0.00–0.05. Useless for ranking.
#
# Now we keep the embedding query SHORT and focused on the single most
# discriminating memory field (key_legal_issues). The full memory still
# goes to the LLM system prompt; only the vector stays tight.
_QUERY_KINDS = ("key_legal_issues",)
_QUERY_MAX_CHARS = 1200


async def _build_case_query(session: AsyncSession, case_id: uuid.UUID) -> str:
    rows = (
        await session.execute(
            select(Memory).where(Memory.case_id == case_id)
        )
    ).scalars().all()
    parts: list[str] = []
    for m in rows:
        if m.kind in _QUERY_KINDS and m.content.strip():
            parts.append(m.content.strip())
    query = "\n\n".join(parts) or "General case review."
    # Keep the embedding query short — long queries dilute cosine similarity
    # against individual email/chunk vectors. Full memory goes to the LLM.
    if len(query) > _QUERY_MAX_CHARS:
        query = query[:_QUERY_MAX_CHARS]
    return query


def _aggregate_score(distances: list[float], top_k: int = 5) -> float:
    """Given cosine distances (lower=closer), return a 0..1 score.
    Uses mean of top-k distances → similarity."""
    if not distances:
        return 0.0
    top = sorted(distances)[:top_k]
    mean_dist = sum(top) / len(top)
    return max(0.0, min(1.0, 1.0 - mean_dist))


@router.post("/cases/{case_id}/relevancy/stream")
async def stream_relevancy(case_id: uuid.UUID):
    """Score every document in the case. Stream per-doc results."""

    async def gen():
        async with new_session() as session:
            s = get_settings()
            case_query = await _build_case_query(session, case_id)
            yield json.dumps({
                "type": "started",
                "case_id": str(case_id),
                "query_preview": case_query[:160],
            }) + "\n"

            # The case query is embedded once per embedding model in use, so
            # each document is scored against a vector from its own space.
            qvecs: dict[str, list[float] | None] = {}

            async def query_vector(model: str) -> list[float] | None:
                if model not in qvecs:
                    try:
                        qvecs[model], _ = await embed_query(case_query, model=model)
                    except EmbeddingUnavailable as e:
                        logger.warning("relevancy: cannot embed query with %s: %s", model, e)
                        qvecs[model] = None
                return qvecs[model]

            # Only classify "own" documents; opposing production is not culled
            # for relevancy (PRD §4.7 is a separate pipeline).
            docs = list(
                (
                    await session.execute(
                        select(Document)
                        .where(
                            Document.case_id == case_id,
                            Document.production_type == "own",
                        )
                        .order_by(Document.created_at.desc())
                    )
                ).scalars().all()
            )
            yield json.dumps({"type": "stage", "stage": "scoring", "doc_count": len(docs)}) + "\n"

            # Render LLM system prompt once (used only for UNCERTAIN docs).
            memory_ctx = await PROMPTS.load_memory_context(session, case_id)
            relevancy_system = PROMPTS.render(PROMPTS.RELEVANCY_SYSTEM, memory_ctx)

            for d in docs:
                # A document is embedded in one call, so its chunks share a model.
                model = (
                    await session.execute(
                        select(Chunk.embedding_model)
                        .where(Chunk.document_id == d.id, Chunk.embedding.is_not(None))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                qvec = await query_vector(model) if model else None
                rows = []
                if qvec is not None:
                    distance = Chunk.embedding.cosine_distance(qvec).label("distance")
                    rows = (
                        await session.execute(
                            select(Chunk, distance)
                            .where(Chunk.document_id == d.id, Chunk.embedding_model == model)
                            .order_by(distance)
                            .limit(20)
                        )
                    ).all()
                if not rows:
                    # Unscored is not the same as irrelevant: if the embedder is
                    # down, hand the document to the lawyer ("uncertain") rather
                    # than silently culling it. Nothing is persisted either way.
                    yield json.dumps({
                        "type": "doc",
                        "document_id": str(d.id),
                        "title": d.title,
                        "label": "irrelevant" if model is None else "uncertain",
                        "score": 0.0,
                        "reasoning": (
                            "No indexed content." if model is None
                            else f"Not scored: embedding model {model} is unavailable."
                        ),
                    }) + "\n"
                    continue

                distances = [float(r[1]) for r in rows]
                score = _aggregate_score(distances)

                # Rerank top candidates for a more accurate borderline score.
                # rerank_texts degrades to input order on its own when Voyage is down.
                top_texts = [r[0].text for r in rows[:10]]
                top_for_llm = await rerank_texts(
                    case_query, top_texts, get_text=lambda t: t, top_k=5
                )

                # Threshold band is the starting position; LLM always writes the
                # "why" (PRD §4.4 requires plain-English reasoning for every
                # classification, not just UNCERTAIN).
                if score >= s.relevancy_high_threshold:
                    label = "relevant"
                elif score < s.relevancy_low_threshold:
                    label = "irrelevant"
                else:
                    label = "uncertain"

                fallback_reason = f"Semantic similarity {score:.2f} vs. case context."
                reasoning = fallback_reason
                # The displayed score is the LLM's confidence in the label
                # (meaningful to a lawyer). Cosine stays as the seed/fallback.
                display_score = score
                user_content = (
                    f"Document title: {d.title}\n"
                    f"Retrieval score (cosine): {score:.3f}\n"
                    f"Preliminary band from cosine threshold: {label.upper()}\n\n"
                    f"Top passages from this document:\n\n"
                    + "\n\n".join(f"— {t[:400]}" for t in top_for_llm)
                )
                try:
                    llm_result = await llm_client.chat_completion(
                        [
                            {"role": "system", "content": relevancy_system},
                            {"role": "user", "content": user_content},
                        ],
                        task="structured",
                        json_mode=True,
                    )
                    data = extract_json(llm_result.text) or {}
                    if isinstance(data, dict):
                        lbl = str(data.get("label", label)).lower().strip()
                        if lbl in {"relevant", "uncertain", "irrelevant"}:
                            label = lbl
                        r_text = str(data.get("reasoning", "")).strip()
                        if r_text:
                            reasoning = r_text[:2000]
                        conf = data.get("confidence")
                        if isinstance(conf, (int, float)):
                            display_score = max(0.0, min(1.0, float(conf)))
                except Exception as e:
                    logger.warning("LLM relevancy reasoning failed: %s", e)

                d.relevancy_label = label
                d.relevancy_score = display_score
                d.relevancy_reasoning = reasoning
                d.relevancy_classified_at = datetime.now(UTC)

                # Audit logs the LLM confidence the UI shows, plus the raw
                # cosine as a debug field — keeps the CSV export and the
                # docs table in agreement on what "score" means.
                await audit.log_event(
                    session,
                    action="relevancy_classified",
                    case_id=case_id,
                    document_id=d.id,
                    actor="ai",
                    summary=f"{label} (conf={display_score:.2f})",
                    metadata={
                        "confidence": display_score,
                        "cosine": score,
                        "label": label,
                    },
                )
                await session.commit()

                yield json.dumps({
                    "type": "doc",
                    "document_id": str(d.id),
                    "title": d.title,
                    "label": label,
                    "score": display_score,
                    "cosine": score,
                    "reasoning": reasoning,
                }) + "\n"

            yield json.dumps({"type": "done", "total": len(docs)}) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson")
