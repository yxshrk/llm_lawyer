"""Pipeline 1 — redaction suggestions on our own production.

For each document:
  0. Only documents going into production are reviewed: relevant ones, and
     members of a family with a relevant document (``db/relevance.py``).
  1. Load chunks + the Case Context Memo.
  2. Send chunks to the LLM in small batches; ask for structured JSON
     ``[{chunk_ordinal, span, label, confidence, reasoning}, ...]``.
  3. Verify every proposed span against the source chunk text and drop the
     ones that aren't there (:mod:`llm_lawyer.pipelines.redaction`).
  4. Persist survivors as ``pending`` redactions.
  5. The attorney reviews each one via ``PATCH /redactions/{id}``; every
     decision is written to the audit trail in the same transaction.

``/run`` (JSON) and ``/stream`` (NDJSON) share one batch loop, so both paths
get identical verification.
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer import audit
from llm_lawyer.db.models import Case, Chunk, Document, Redaction
from llm_lawyer.db.relevance import production_status, relevant_families
from llm_lawyer.db.session import SessionDep, new_session
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.pipelines.redaction import (
    format_chunk_batch,
    parse_redaction_response,
    span_in_text,
)

router = APIRouter(tags=["redactions"])

BatchSize = Annotated[int, Query(ge=1, le=20)]


class RunResponse(BaseModel):
    document_id: uuid.UUID
    created: int
    rejected_spans: int = 0
    failed_batches: int = 0
    provider: str | None = None
    model: str | None = None


class RedactionOut(BaseModel):
    id: uuid.UUID
    document_id: uuid.UUID
    chunk_id: uuid.UUID | None
    page: int | None
    bbox: list[float] | None
    text_span: str
    label: str
    confidence: float | None
    reasoning: str | None
    status: str
    modified_span: str | None = None

    @classmethod
    def of(cls, r: Redaction) -> RedactionOut:
        return cls(
            id=r.id,
            document_id=r.document_id,
            chunk_id=r.chunk_id,
            page=r.page,
            bbox=r.bbox,
            text_span=r.text_span,
            label=r.label,
            confidence=r.confidence,
            reasoning=r.reasoning,
            status=r.status,
            modified_span=r.modified_span,
        )


class ReviewIn(BaseModel):
    status: Literal["pending", "accepted", "rejected", "modified"]
    modified_span: str | None = None


class PipelineError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


async def _load_document_chunks(
    session: AsyncSession, document_id: uuid.UUID
) -> tuple[Document, list[Chunk]]:
    doc = await session.get(Document, document_id)
    if doc is None:
        raise PipelineError(404, "Document not found")
    if doc.production_type != "own":
        # Pipeline isolation: opposing counsel's production has its own
        # review pipeline and must never enter our privilege log.
        raise PipelineError(409, "Redaction review only runs on our own production")
    produced, why_not = await production_status(session, doc)
    if not produced:
        # Relevance first, then redaction: a document that isn't going out
        # needs no redactions, and redacting it would pad the privilege log.
        raise PipelineError(409, why_not or "Not in production")
    chunks = list(
        (
            await session.execute(
                select(Chunk).where(Chunk.document_id == document_id).order_by(Chunk.ordinal)
            )
        ).scalars()
    )
    if not chunks:
        raise PipelineError(422, "Document has no chunks")
    return doc, chunks


async def _redaction_events(
    session: AsyncSession,
    doc: Document,
    chunks: list[Chunk],
    *,
    batch_size: int,
    replace: bool,
) -> AsyncIterator[dict[str, Any]]:
    """The batch loop shared by /run and /stream. Commits after every batch so
    a client disconnect keeps the batches that already finished."""
    if replace:
        await session.execute(
            delete(Redaction).where(
                Redaction.document_id == doc.id, Redaction.status == "pending"
            )
        )
        await session.commit()

    memory_ctx = await PROMPTS.load_memory_context(session, doc.case_id)
    system_prompt = PROMPTS.render(PROMPTS.REDACTION_SYSTEM, memory_ctx)

    total_batches = (len(chunks) + batch_size - 1) // batch_size
    yield {"type": "started", "total_batches": total_batches, "chunk_count": len(chunks)}

    total_created = 0
    for batch_idx, start in enumerate(range(0, len(chunks), batch_size), start=1):
        batch = chunks[start : start + batch_size]
        yield {"type": "batch_start", "batch": batch_idx, "total_batches": total_batches}

        try:
            result = await llm_client.chat_completion(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": format_chunk_batch(batch)},
                ],
                task="structured",
            )
        except Exception as e:  # noqa: BLE001 — one failed batch must not abort the document
            yield {"type": "batch_done", "batch": batch_idx, "created": 0, "error": str(e)}
            continue

        by_ordinal = {c.ordinal: c for c in batch}
        parsed = parse_redaction_response(
            result.text, {o: c.text for o, c in by_ordinal.items()}
        )
        for proposal in parsed.accepted:
            chunk = by_ordinal[proposal.chunk_ordinal]
            red = Redaction(
                document_id=doc.id,
                chunk_id=chunk.id,
                page=chunk.page,
                bbox=chunk.bbox,
                text_span=proposal.span,
                label=proposal.label,
                confidence=proposal.confidence,
                reasoning=proposal.reasoning,
            )
            session.add(red)
            await session.flush()  # assign id for the event
            yield {"type": "redaction", "redaction": RedactionOut.of(red).model_dump(mode="json")}
        await session.commit()

        total_created += len(parsed.accepted)
        yield {
            "type": "batch_done",
            "batch": batch_idx,
            "created": len(parsed.accepted),
            "rejected": parsed.rejected,
            "provider": result.provider,
            "model": result.model,
        }

    yield {"type": "done", "total": total_created}


@router.post("/documents/{document_id}/redactions/run", response_model=RunResponse)
async def run_redactions(
    document_id: uuid.UUID,
    session: SessionDep,
    batch_size: BatchSize = 5,
    replace: bool = True,
) -> RunResponse:
    try:
        doc, chunks = await _load_document_chunks(session, document_id)
    except PipelineError as e:
        raise HTTPException(e.status_code, e.message) from e

    out = RunResponse(document_id=document_id, created=0)
    async for ev in _redaction_events(
        session, doc, chunks, batch_size=batch_size, replace=replace
    ):
        if ev["type"] != "batch_done":
            continue
        out.created += ev["created"]
        out.rejected_spans += ev.get("rejected", 0)
        if "error" in ev:
            out.failed_batches += 1
        else:
            out.provider, out.model = ev["provider"], ev["model"]
    return out


@router.post("/documents/{document_id}/redactions/stream")
async def stream_redactions(
    document_id: uuid.UUID,
    batch_size: BatchSize = 5,
    replace: bool = True,
) -> StreamingResponse:
    """NDJSON stream of redaction progress. One JSON object per line:
      {"type": "started", "total_batches": int, "chunk_count": int}
      {"type": "batch_start", "batch": int, "total_batches": int}
      {"type": "redaction", "redaction": {...}}
      {"type": "batch_done", "batch": int, "created": int, "rejected": int,
       "provider": str, "model": str}        # or {"error": str} on failure
      {"type": "done", "total": int}
      {"type": "error", "message": str}
    """

    async def gen() -> AsyncIterator[str]:
        # A dedicated session: the generator outlives the request scope.
        async with new_session() as session:
            try:
                doc, chunks = await _load_document_chunks(session, document_id)
            except PipelineError as e:
                yield json.dumps({"type": "error", "message": e.message}) + "\n"
                return
            async for ev in _redaction_events(
                session, doc, chunks, batch_size=batch_size, replace=replace
            ):
                yield json.dumps(ev) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@router.post("/cases/{case_id}/redactions/stream")
async def stream_case_redactions(
    case_id: uuid.UUID,
    batch_size: BatchSize = 5,
    only_new: bool = True,
) -> StreamingResponse:
    """Redaction review across the case's production, in one NDJSON stream.

    Covers every own document going into production (relevant, or in a
    family with a relevant document). With ``only_new`` (default) documents
    that already have redaction suggestions are skipped; otherwise their
    pending suggestions are replaced. Each document's events are the
    single-document stream's, tagged with ``document_id``:
      {"type": "started", "documents": int, "not_in_production": int}
      {"type": "document", "document_id", "title", "position": int}
      ...per-document events...
      {"type": "done", "documents": int, "total": int}
    """
    async with new_session() as session:
        if await session.get(Case, case_id) is None:
            raise HTTPException(404, "Case not found")
        docs = (
            await session.execute(
                select(Document)
                .where(Document.case_id == case_id, Document.production_type == "own")
                .order_by(Document.created_at)
            )
        ).scalars().all()
        families = await relevant_families(session, case_id)
        produced = [
            d for d in docs if d.relevancy_label == "relevant" or d.email_id in families
        ]
        if only_new:
            done = set(
                (
                    await session.execute(
                        select(Redaction.document_id)
                        .where(Redaction.document_id.in_([d.id for d in produced]))
                        .distinct()
                    )
                ).scalars()
            )
            todo = [(d.id, d.title) for d in produced if d.id not in done]
        else:
            todo = [(d.id, d.title) for d in produced]
        not_in_production = len(docs) - len(produced)

    async def gen() -> AsyncIterator[str]:
        yield json.dumps({"type": "started", "documents": len(todo),
                          "not_in_production": not_in_production}) + "\n"
        created = 0
        async with new_session() as session:
            for position, (doc_id, title) in enumerate(todo, start=1):
                yield json.dumps({"type": "document", "document_id": str(doc_id),
                                  "title": title, "position": position}) + "\n"
                try:
                    doc, chunks = await _load_document_chunks(session, doc_id)
                except PipelineError as e:  # deleted or re-decided since the run began
                    yield json.dumps({"type": "error", "document_id": str(doc_id),
                                      "message": e.message}) + "\n"
                    continue
                async for ev in _redaction_events(
                    session, doc, chunks, batch_size=batch_size, replace=not only_new
                ):
                    if ev["type"] == "done":
                        created += ev["total"]
                    yield json.dumps({**ev, "document_id": str(doc_id)}) + "\n"
        yield json.dumps({"type": "done", "documents": len(todo), "total": created}) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@router.get("/documents/{document_id}/redactions", response_model=list[RedactionOut])
async def list_redactions(document_id: uuid.UUID, session: SessionDep) -> list[RedactionOut]:
    rows = (
        await session.execute(
            select(Redaction)
            .where(Redaction.document_id == document_id)
            .order_by(Redaction.page.asc().nulls_last(), Redaction.created_at.asc())
        )
    ).scalars()
    return [RedactionOut.of(r) for r in rows]


@router.patch("/redactions/{redaction_id}", response_model=RedactionOut)
async def review_redaction(
    redaction_id: uuid.UUID, body: ReviewIn, session: SessionDep
) -> RedactionOut:
    r = await session.get(Redaction, redaction_id)
    if r is None:
        raise HTTPException(404, "Redaction not found")

    if body.modified_span is not None:
        # A lawyer-edited span is held to the same rule as the model's: it
        # must exist in the source text it claims to redact.
        chunk = await session.get(Chunk, r.chunk_id) if r.chunk_id else None
        if chunk is not None and not span_in_text(body.modified_span.strip(), chunk.text):
            raise HTTPException(422, "modified_span does not occur in the source text")
        r.modified_span = body.modified_span.strip()
    if body.status == "modified" and not r.modified_span:
        raise HTTPException(422, "status 'modified' requires modified_span")

    previous_status = r.status
    r.status = body.status
    r.reviewed_at = datetime.now(UTC)
    doc = await session.get(Document, r.document_id)
    # Decision of record: if the audit row can't be written, the decision
    # isn't saved either (required=True fails closed).
    await audit.log_event(
        session,
        action=f"redaction_{body.status}",
        case_id=doc.case_id if doc else None,
        document_id=r.document_id,
        actor="lawyer",
        target_type="redaction",
        target_id=str(r.id),
        summary=f"[{r.label}] {r.text_span[:80]}",
        metadata={
            "label": r.label,
            "confidence": r.confidence,
            "previous_status": previous_status,
            "modified_span": r.modified_span,
        },
        required=True,
    )
    await session.commit()
    return RedactionOut.of(r)
