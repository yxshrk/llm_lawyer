"""Relevance review over our own production (first pass).

``POST /cases/{case_id}/relevancy/stream?mode=pending|all``

Every own-production document is reviewed against the case's saved rubric by
:mod:`llm_lawyer.pipelines.relevance`: the whole document is read, and the
decision comes back with the rubric issues it bears on and verified quotes.

Before review, cheap search signals (:mod:`llm_lawyer.rag.signals`) put the
likeliest-relevant documents at the front of the queue and give the reviewer
factual hints. They never decide a label. Documents are reviewed
concurrently (bounded by ``llm_max_concurrency``) and streamed back as NDJSON
in the order they finish.

* ``pending`` (default) reviews documents never reviewed, or reviewed under
  an older rubric version.
* ``all`` reviews every document again.

Either way a lawyer's decision is never overwritten, including one made while
the run is in progress.

Opposing counsel's production is not reviewed for relevance; it has its own
pipeline (``opposing.py``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer import audit
from llm_lawyer.api.routes.rubric import latest_rubric
from llm_lawyer.config import get_settings
from llm_lawyer.db.models import Case, Chunk, Document
from llm_lawyer.db.session import new_session
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.pipelines.relevance import Decision, document_windows, review_document
from llm_lawyer.pipelines.rubric import Rubric, render_rubric
from llm_lawyer.rag.signals import Signals, gather_signals

logger = logging.getLogger(__name__)
router = APIRouter(tags=["relevancy"])

# Documents loaded (and their reviews in flight) at a time.
_PAGE_SIZE = 20

_NOT_LAWYER_DECIDED = or_(Document.relevancy_source.is_(None), Document.relevancy_source != "lawyer")


@dataclass(frozen=True)
class _Run:
    case_id: uuid.UUID
    rubric_id: uuid.UUID
    rubric_version: int
    rubric: Rubric
    system_prompt: str

    @property
    def issue_order(self) -> list[str]:
        return [i.id for i in self.rubric.issues]


def _line(**event: Any) -> str:
    return json.dumps(event) + "\n"


async def _documents_to_review(
    session: AsyncSession, case_id: uuid.UUID, rubric_id: uuid.UUID, mode: str
) -> list[uuid.UUID]:
    stmt = select(Document.id).where(
        Document.case_id == case_id,
        Document.production_type == "own",
        _NOT_LAWYER_DECIDED,
    )
    if mode == "pending":
        stmt = stmt.where(
            or_(Document.relevancy_rubric_id.is_(None), Document.relevancy_rubric_id != rubric_id)
        )
    return list((await session.execute(stmt.order_by(Document.created_at))).scalars())


async def _load_page(
    session: AsyncSession, ids: Sequence[uuid.UUID], window_tokens: int
) -> list[tuple[uuid.UUID, str, list[str]]]:
    """(id, title, windows) per document. Selects chunk text only, never the
    embedding vectors."""
    titles = dict(
        (await session.execute(select(Document.id, Document.title).where(Document.id.in_(ids))))
        .tuples()
        .all()
    )
    chunks: dict[uuid.UUID, list[Any]] = defaultdict(list)
    rows = await session.execute(
        select(Chunk.document_id, Chunk.ordinal, Chunk.text, Chunk.token_count)
        .where(Chunk.document_id.in_(ids))
        .order_by(Chunk.document_id, Chunk.ordinal)
    )
    for row in rows:
        chunks[row.document_id].append(row)
    return [
        (doc_id, titles[doc_id], document_windows(chunks[doc_id], window_tokens))
        for doc_id in ids
        if doc_id in titles  # deleted since the run started
    ]


async def _save(
    session: AsyncSession,
    run: _Run,
    doc_id: uuid.UUID,
    decision: Decision,
    parts: int,
    signals: Signals | None = None,
) -> bool:
    """Persist an AI decision unless, since the page was loaded, a lawyer has
    decided the document or it has been deleted."""
    result = await session.execute(
        update(Document)
        .where(Document.id == doc_id, _NOT_LAWYER_DECIDED)
        .values(
            relevancy_label=decision.label,
            relevancy_score=decision.confidence,
            relevancy_reasoning=decision.reasoning,
            relevancy_issues=decision.issues,
            relevancy_evidence=[e.as_dict() for e in decision.evidence],
            relevancy_source="ai",
            relevancy_signals=signals.as_dict() if signals else None,
            relevancy_rubric_id=run.rubric_id,
            relevancy_classified_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.rollback()
        return False
    await audit.log_event(
        session,
        action="relevancy_classified",
        case_id=run.case_id,
        document_id=doc_id,
        actor="ai",
        summary=f"{decision.label} · {', '.join(decision.issues) or 'no issues'}",
        metadata={
            "label": decision.label,
            "confidence": decision.confidence,
            "issues": decision.issues,
            "evidence": [e.as_dict() for e in decision.evidence],
            "rubric_version": run.rubric_version,
            "rejected_quotes": decision.rejected_quotes,
            "parts": parts,
        },
    )
    await session.commit()
    return True


async def _events(run: _Run, doc_ids: list[uuid.UUID], skipped: int) -> AsyncIterator[str]:
    s = get_settings()
    semaphore = asyncio.Semaphore(s.llm_max_concurrency)
    counts: Counter[str] = Counter()
    yield _line(type="started", total=len(doc_ids), skipped=skipped,
                rubric_version=run.rubric_version)

    async with new_session() as session:
        signals = await gather_signals(session, doc_ids, run.rubric)
        # Likeliest-relevant first; ties keep upload order (sort is stable).
        doc_ids = sorted(doc_ids, key=lambda d: signals[d].priority, reverse=True)

        async def review(doc_id: uuid.UUID, title: str, windows: list[str]):
            decision = await review_document(
                system_prompt=run.system_prompt,
                title=title,
                windows=windows,
                issue_order=run.issue_order,
                semaphore=semaphore,
                hints=signals[doc_id].hints(),
            )
            return doc_id, title, len(windows), decision

        for start in range(0, len(doc_ids), _PAGE_SIZE):
            page = await _load_page(session, doc_ids[start:start + _PAGE_SIZE],
                                    s.relevance_window_tokens)
            tasks = [asyncio.create_task(review(*doc)) for doc in page]
            try:
                for next_done in asyncio.as_completed(tasks):
                    doc_id, title, parts, decision = await next_done
                    base = {"type": "doc", "document_id": str(doc_id), "title": title}
                    if decision.error:
                        # Nothing was read, so nothing is recorded; the next
                        # "pending" run picks the document up again.
                        counts["failed"] += 1
                        yield _line(**base, error=decision.error)
                        continue
                    if not await _save(session, run, doc_id, decision, parts, signals[doc_id]):
                        counts["skipped"] += 1
                        yield _line(**base, skipped="decided by a lawyer or deleted during the run")
                        continue
                    counts[decision.label] += 1
                    yield _line(
                        **base,
                        label=decision.label,
                        confidence=decision.confidence,
                        issues=decision.issues,
                        evidence=[e.as_dict() for e in decision.evidence],
                        reasoning=decision.reasoning,
                        parts=parts,
                        signals=signals[doc_id].as_dict(),
                    )
            finally:
                # On client disconnect, stop paying for reviews nobody will see.
                for t in tasks:
                    t.cancel()

    yield _line(type="done", total=len(doc_ids), **counts)


@router.post("/cases/{case_id}/relevancy/stream")
async def stream_relevancy(
    case_id: uuid.UUID, mode: Literal["pending", "all"] = "pending"
) -> StreamingResponse:
    # Everything that can fail fast is checked before streaming starts, so
    # it surfaces as a real HTTP status rather than a mid-stream event.
    async with new_session() as session:
        if await session.get(Case, case_id) is None:
            raise HTTPException(404, "Case not found")
        rubric_row = await latest_rubric(session, case_id)
        if rubric_row is None:
            raise HTTPException(409, "Save a relevance rubric for this case first")
        if not llm_client.configured_providers():
            raise HTTPException(503, "No LLM provider is configured")
        doc_ids = await _documents_to_review(session, case_id, rubric_row.id, mode)
        own_total = (
            await session.execute(
                select(func.count()).select_from(Document).where(
                    Document.case_id == case_id, Document.production_type == "own"
                )
            )
        ).scalar_one()
        memory = await PROMPTS.load_memory_context(session, case_id)

    rubric = Rubric.model_validate(rubric_row.content)
    run = _Run(
        case_id=case_id,
        rubric_id=rubric_row.id,
        rubric_version=rubric_row.version,
        rubric=rubric,
        # One system prompt for the whole run: byte-identical across documents,
        # so providers can serve it from the prompt cache after the first call.
        system_prompt=PROMPTS.render(
            PROMPTS.RELEVANCE_REVIEW_SYSTEM, {**memory, "rubric": render_rubric(rubric)}
        ),
    )
    return StreamingResponse(
        _events(run, doc_ids, skipped=own_total - len(doc_ids)),
        media_type="application/x-ndjson",
    )
