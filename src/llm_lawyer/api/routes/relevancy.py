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

Exact duplicates (same ``sha256``) get one decision. If a copy already has a
lawyer's decision, or an AI decision under the current rubric, the others
inherit it without being read. Otherwise the earliest copy is read and the
rest inherit its decision (``relevancy_source = "duplicate"``, pointing at
it through ``relevancy_basis_id``). Families (an email and its attachments)
are not decided here: they are produced whole, which
:func:`llm_lawyer.db.relevance.relevant_families` works out from the current
decisions.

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
from sqlalchemy import String, any_, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer import audit
from llm_lawyer.config import get_settings
from llm_lawyer.db.models import Case, Chunk, Document
from llm_lawyer.db.relevance import (
    NOT_LAWYER_DECIDED,
    latest_rubric,
    lawyer_precedents,
    uuid_array,
)
from llm_lawyer.db.session import new_session
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.pipelines.relevance import Decision, document_windows, review_document
from llm_lawyer.pipelines.rubric import Rubric, render_rubric
from llm_lawyer.rag.signals import Signals, gather_signals

logger = logging.getLogger(__name__)
router = APIRouter(tags=["relevancy"])

# Documents loaded (and their reviews in flight) at a time. Bounds memory on
# large cases; the LLM concurrency limit is separate (llm_max_concurrency).
_PAGE_SIZE = 20


@dataclass(frozen=True)
class _Run:
    """Everything fixed for the duration of one review run."""

    case_id: uuid.UUID
    rubric_id: uuid.UUID  # the rubric version every decision in this run is made under
    rubric_version: int
    rubric: Rubric
    system_prompt: str  # identical for every document, so it's prompt-cached

    @property
    def issue_order(self) -> list[str]:
        return [i.id for i in self.rubric.issues]


def _line(**event: Any) -> str:
    """One NDJSON line of the response stream."""
    return json.dumps(event) + "\n"


async def _documents_to_review(
    session: AsyncSession, case_id: uuid.UUID, rubric_id: uuid.UUID, mode: str
) -> list[uuid.UUID]:
    """Own-production documents a lawyer hasn't decided; in "pending" mode,
    only those not yet reviewed under the current rubric. Upload order."""
    stmt = select(Document.id).where(
        Document.case_id == case_id,
        Document.production_type == "own",
        NOT_LAWYER_DECIDED,
    )
    if mode == "pending":
        stmt = stmt.where(
            or_(Document.relevancy_rubric_id.is_(None), Document.relevancy_rubric_id != rubric_id)
        )
    return list((await session.execute(stmt.order_by(Document.created_at))).scalars())


async def _titles(session: AsyncSession, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Document titles, for the stream events. Deleted documents are absent."""
    rows = await session.execute(
        select(Document.id, Document.title).where(Document.id == any_(uuid_array(ids)))
    )
    return dict(rows.tuples().all())


async def _load_windows(
    session: AsyncSession, ids: Sequence[uuid.UUID], window_tokens: int
) -> dict[uuid.UUID, list[str]]:
    """Each document's text as review windows. Selects chunk text only, never
    the embedding vectors."""
    chunks: dict[uuid.UUID, list[Any]] = defaultdict(list)
    rows = await session.execute(
        select(Chunk.document_id, Chunk.ordinal, Chunk.text, Chunk.token_count)
        .where(Chunk.document_id == any_(uuid_array(ids)))
        .order_by(Chunk.document_id, Chunk.ordinal)
    )
    for row in rows:
        chunks[row.document_id].append(row)
    return {doc_id: document_windows(chunks[doc_id], window_tokens) for doc_id in ids}


@dataclass
class _Plan:
    """Which documents get read, and which inherit an exact duplicate's decision."""

    review: list[uuid.UUID]
    # Inherit from a copy decided before this run (by a lawyer, or by the AI
    # under the current rubric): no reading needed.
    copy_now: dict[uuid.UUID, uuid.UUID]
    # Inherit from a copy read in this run, once its decision is saved.
    copy_after: dict[uuid.UUID, list[uuid.UUID]]

    @property
    def duplicates(self) -> int:
        return len(self.copy_now) + sum(map(len, self.copy_after.values()))


async def _plan(session: AsyncSession, run: _Run, doc_ids: list[uuid.UUID]) -> _Plan:
    """Group the run's documents by content hash so each text is read once."""
    shas = dict(
        (
            await session.execute(
                select(Document.id, Document.sha256).where(Document.id == any_(uuid_array(doc_ids)))
            )
        ).tuples().all()
    )
    in_run = set(doc_ids)

    # 1. Copies already decided outside this run: one decision per hash that
    #    the run's copies can reuse without being read.
    reusable: dict[str, uuid.UUID] = {}  # sha256 -> document whose decision to reuse
    wanted = {sha for sha in shas.values() if sha}
    if wanted:
        decided = await session.execute(
            select(Document.id, Document.sha256, Document.relevancy_source,
                   Document.relevancy_rubric_id)
            .where(
                Document.case_id == run.case_id,
                Document.production_type == "own",
                Document.sha256 == any_(literal(sorted(wanted), ARRAY(String))),
                Document.relevancy_label.is_not(None),
            )
            # A lawyer's decision wins over the AI's; then the oldest copy.
            .order_by((Document.relevancy_source != "lawyer"), Document.created_at)
        )
        for doc_id, sha, source, rubric_id in decided:
            if doc_id in in_run or sha in reusable:
                continue  # being re-reviewed now, or the hash already has a source
            # A lawyer's decision always holds; an AI one only if it was made
            # under the current rubric (older ones are out of date).
            if source == "lawyer" or rubric_id == run.rubric_id:
                reusable[sha] = doc_id

    # 2. Everything else: read the first copy of each text, and have the
    #    other copies follow it once it's decided.
    plan = _Plan([], {}, {})
    first_copy: dict[str, uuid.UUID] = {}  # sha256 -> the copy that gets read
    for doc_id in doc_ids:  # upload order, so the earliest copy is the one read
        sha = shas.get(doc_id)
        if sha in reusable:
            plan.copy_now[doc_id] = reusable[sha]
        elif sha in first_copy:
            plan.copy_after[first_copy[sha]].append(doc_id)
        else:
            plan.review.append(doc_id)
            if sha:
                first_copy[sha] = doc_id
                plan.copy_after[doc_id] = []
    return plan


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
    # A conditional UPDATE rather than load-modify-save: the WHERE clause
    # re-checks "not decided by a lawyer" at the moment of writing, so a
    # lawyer's decision made while the LLM was thinking always wins.
    result = await session.execute(
        update(Document)
        .where(Document.id == doc_id, NOT_LAWYER_DECIDED)
        .values(
            relevancy_label=decision.label,
            relevancy_score=decision.confidence,
            relevancy_reasoning=decision.reasoning,
            relevancy_issues=decision.issues,
            relevancy_evidence=[e.as_dict() for e in decision.evidence],
            relevancy_source="ai",
            relevancy_basis_id=None,  # read directly, not copied from a duplicate
            relevancy_ai_label=decision.label,  # kept even if a lawyer later overrules
            relevancy_signals=signals.as_dict() if signals else None,
            relevancy_rubric_id=run.rubric_id,
            relevancy_classified_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:  # no row matched: lawyer-decided or deleted
        await session.rollback()
        return False
    # The audit row records the whole decision, so the trail shows what the
    # AI said and why even after the document's row is overwritten.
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


async def _copy(
    session: AsyncSession, run: _Run, target: uuid.UUID, basis_id: uuid.UUID
) -> Document | None:
    """Give ``target`` the decision of its exact duplicate ``basis_id``.
    Returns the basis, or None if there was nothing to copy or the target
    was decided by a lawyer (or deleted) meanwhile."""
    # Lock the basis: a lawyer deciding it meanwhile would copy their decision
    # to this target too, and must land after (not under) this copy.
    basis = (
        await session.execute(
            select(Document)
            .where(Document.id == basis_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if basis is None or basis.relevancy_label is None:
        await session.rollback()
        return None
    # Point at the original decision, not at another copy of it.
    origin = basis.relevancy_basis_id if basis.relevancy_source == "duplicate" else basis.id
    result = await session.execute(
        update(Document)
        .where(Document.id == target, NOT_LAWYER_DECIDED)
        .values(
            relevancy_label=basis.relevancy_label,
            relevancy_score=basis.relevancy_score,
            relevancy_reasoning=basis.relevancy_reasoning,
            relevancy_issues=basis.relevancy_issues,
            relevancy_evidence=basis.relevancy_evidence,
            relevancy_source="duplicate",
            # A copy of a lawyer's decision was never an AI decision.
            relevancy_ai_label=basis.relevancy_ai_label if basis.relevancy_source != "lawyer" else None,
            relevancy_basis_id=origin or basis.id,
            relevancy_signals=None,
            relevancy_rubric_id=run.rubric_id,
            relevancy_classified_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.rollback()
        return None
    await audit.log_event(
        session,
        action="relevancy_classified",
        case_id=run.case_id,
        document_id=target,
        actor="ai",
        summary=f"{basis.relevancy_label} · exact duplicate of {basis.title}",
        metadata={
            "label": basis.relevancy_label,
            "duplicate_of": str(origin or basis.id),
            "basis_source": basis.relevancy_source,
            "rubric_version": run.rubric_version,
        },
    )
    await session.commit()
    return basis


async def _events(run: _Run, doc_ids: list[uuid.UUID], skipped: int) -> AsyncIterator[str]:
    """The review run, as NDJSON lines:

    1. plan exact duplicates (each text is read once);
    2. hand out decisions that need no reading (copies of decided duplicates);
    3. gather search signals and order the queue, likeliest-relevant first;
    4. review page by page, concurrently, streaming each result as it lands.
    """
    s = get_settings()
    semaphore = asyncio.Semaphore(s.llm_max_concurrency)  # max LLM calls in flight
    counts: Counter[str] = Counter()  # totals for the final "done" event

    async with new_session() as session:
        # Steps 1 and 2: duplicates.
        plan = await _plan(session, run, doc_ids)
        titles = await _titles(session, doc_ids)
        yield _line(type="started", total=len(doc_ids), skipped=skipped,
                    duplicates=plan.duplicates, rubric_version=run.rubric_version)

        async def copies(targets: list[uuid.UUID], basis_id: uuid.UUID) -> AsyncIterator[str]:
            """Copy ``basis_id``'s decision to each target and stream the result."""
            for target in targets:
                base = {"type": "doc", "document_id": str(target), "title": titles.get(target)}
                basis = await _copy(session, run, target, basis_id)
                if basis is None:
                    counts["skipped"] += 1
                    yield _line(**base, skipped="decided by a lawyer or deleted during the run")
                    continue
                counts[basis.relevancy_label] += 1
                counts["duplicates"] += 1
                yield _line(
                    **base,
                    label=basis.relevancy_label,
                    confidence=basis.relevancy_score,
                    issues=basis.relevancy_issues or [],
                    evidence=basis.relevancy_evidence or [],
                    reasoning=basis.relevancy_reasoning,
                    duplicate_of=str(basis.id),
                )

        for target, basis_id in plan.copy_now.items():
            async for line in copies([target], basis_id):
                yield line

        # Step 3: signals decide the order of the queue, never a label.
        signals = await gather_signals(session, plan.review, run.rubric)
        # Likeliest-relevant first; ties keep upload order (sort is stable).
        queue = sorted(plan.review, key=lambda d: signals[d].priority, reverse=True)

        async def review(doc_id: uuid.UUID, windows: list[str]):
            """Review one document; returns (id, number of windows, decision)."""
            decision = await review_document(
                system_prompt=run.system_prompt,
                title=titles.get(doc_id, ""),
                windows=windows,
                issue_order=run.issue_order,
                semaphore=semaphore,
                hints=signals[doc_id].hints(),
            )
            return doc_id, len(windows), decision

        # Step 4: review. Each page's documents run concurrently (the
        # semaphore caps LLM calls) and are saved and streamed in the order
        # they finish, so the UI fills in live.
        for start in range(0, len(queue), _PAGE_SIZE):
            page = queue[start:start + _PAGE_SIZE]
            windows = await _load_windows(session, page, s.relevance_window_tokens)
            tasks = [asyncio.create_task(review(d, windows[d])) for d in page if d in titles]
            try:
                for next_done in asyncio.as_completed(tasks):
                    doc_id, parts, decision = await next_done
                    base = {"type": "doc", "document_id": str(doc_id), "title": titles[doc_id]}
                    duplicates = plan.copy_after.get(doc_id, [])
                    if decision.error:
                        # Nothing was read, so nothing is recorded; the next
                        # "pending" run picks the document (and copies) up again.
                        counts["failed"] += 1 + len(duplicates)
                        yield _line(**base, error=decision.error)
                        for dup in duplicates:
                            yield _line(type="doc", document_id=str(dup), title=titles.get(dup),
                                        error="its exact duplicate could not be reviewed")
                        continue
                    if not await _save(session, run, doc_id, decision, parts, signals[doc_id]):
                        counts["skipped"] += 1
                        yield _line(**base, skipped="decided by a lawyer or deleted during the run")
                    else:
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
                    # The copies follow whatever the document now says, even
                    # if a lawyer decided it mid-run.
                    async for line in copies(duplicates, doc_id):
                        yield line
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
        precedents = await lawyer_precedents(session, case_id)

    rubric = Rubric.model_validate(rubric_row.content)
    run = _Run(
        case_id=case_id,
        rubric_id=rubric_row.id,
        rubric_version=rubric_row.version,
        rubric=rubric,
        # One system prompt for the whole run: byte-identical across documents,
        # so providers can serve it from the prompt cache after the first call.
        system_prompt=PROMPTS.render(
            PROMPTS.RELEVANCE_REVIEW_SYSTEM,
            {**memory, "rubric": render_rubric(rubric), "precedents": precedents},
        ),
    )
    return StreamingResponse(
        _events(run, doc_ids, skipped=own_total - len(doc_ids)),
        media_type="application/x-ndjson",
    )
