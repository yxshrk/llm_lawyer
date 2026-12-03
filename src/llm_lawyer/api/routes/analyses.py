"""Memo + strengths/weaknesses generation, as map-reduce.

  * **Map** — :func:`llm_lawyer.pipelines.summarise.summarise_chunks` produces
    a one-sentence summary per chunk, in token-bounded batches run
    concurrently.
  * **Reduce** — one synthesis call over the ordered summaries, with the Case
    Context Memo in the system prompt. Case memory goes only into the reduce
    step; the per-chunk summaries don't need it.
"""
from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer.db.models import Chunk, Document, DocumentAnalysis, Memo
from llm_lawyer.db.session import SessionDep, new_session
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.llm.structured import extract_json
from llm_lawyer.pipelines.summarise import summarise_chunks

logger = logging.getLogger(__name__)

router = APIRouter(tags=["analyses"])

_LLM_UNAVAILABLE = "Something went wrong — please try again. Your documents are safe."


class MemoOut(BaseModel):
    document_id: uuid.UUID
    content: str
    model: str | None


class SWOut(BaseModel):
    document_id: uuid.UUID
    content: dict
    model: str | None


async def _load(session: AsyncSession, document_id: uuid.UUID) -> tuple[Document, list[Chunk]]:
    doc = await session.get(Document, document_id)
    if doc is None:
        raise HTTPException(404, "Document not found")
    chunks = list(
        (
            await session.execute(
                select(Chunk).where(Chunk.document_id == document_id).order_by(Chunk.ordinal)
            )
        ).scalars()
    )
    if not chunks:
        raise HTTPException(422, "Document has no chunks")
    return doc, chunks


def _bulleted(chunks: list[Chunk], summaries: dict[int, str]) -> str:
    lines = []
    for c in chunks:
        page = f" p{c.page + 1}" if c.page is not None else ""
        lines.append(f"[#{c.ordinal}]{page}: {summaries[c.ordinal]}")
    return "\n".join(lines)


async def _reduce(
    session: AsyncSession,
    doc: Document,
    chunks: list[Chunk],
    summaries: dict[int, str],
    system_template: str,
    *,
    task: llm_client.Task,
    json_mode: bool = False,
) -> llm_client.ChatResult:
    memory_ctx = await PROMPTS.load_memory_context(session, doc.case_id)
    return await llm_client.chat_completion(
        [
            {"role": "system", "content": PROMPTS.render(system_template, memory_ctx)},
            {
                "role": "user",
                "content": (
                    f"Document title: {doc.title}\n\n"
                    f"Per-chunk summaries:\n{_bulleted(chunks, summaries)}"
                ),
            },
        ],
        task=task,
        json_mode=json_mode,
    )


def _normalize_sw(raw: Any) -> dict:
    """Coerce whatever the LLM returns into the frontend's expected shape:
        {strengths: [{point, detail, citations, confidence}], weaknesses: [...]}
    Malformed items are dropped rather than crashing the UI."""
    if not isinstance(raw, dict):
        raw = {}
    out: dict[str, list[dict]] = {"strengths": [], "weaknesses": []}
    for key in ("strengths", "weaknesses"):
        items = raw.get(key, [])
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, str):
                out[key].append(
                    {"point": item[:120], "detail": item, "citations": [], "confidence": 0.5}
                )
                continue
            if not isinstance(item, dict):
                continue
            citations = item.get("citations", [])
            if not isinstance(citations, list):
                citations = []
            citations = [int(c) for c in citations if str(c).strip().isdigit()]
            try:
                confidence = float(item.get("confidence", 0.5))
            except (TypeError, ValueError):
                confidence = 0.5
            out[key].append(
                {
                    "point": str(item.get("point", "")).strip() or "Untitled",
                    "detail": str(item.get("detail", "")).strip(),
                    "citations": citations,
                    "confidence": max(0.0, min(1.0, confidence)),
                }
            )
    return out


@router.post("/documents/{document_id}/memo", response_model=MemoOut)
async def generate_memo(document_id: uuid.UUID, session: SessionDep) -> MemoOut:
    doc, chunks = await _load(session, document_id)
    try:
        summaries = await summarise_chunks(chunks)
        result = await _reduce(
            session, doc, chunks, summaries, PROMPTS.MEMO_SYSTEM, task="narrative"
        )
    except Exception as e:
        logger.warning("memo generation failed for %s: %s", document_id, e)
        raise HTTPException(503, f"{_LLM_UNAVAILABLE} ({type(e).__name__})") from e

    session.add(Memo(document_id=document_id, content=result.text, model=result.model))
    await session.commit()
    return MemoOut(document_id=document_id, content=result.text, model=result.model)


@router.get("/documents/{document_id}/memo", response_model=MemoOut | None)
async def get_latest_memo(document_id: uuid.UUID, session: SessionDep) -> MemoOut | None:
    m = (
        await session.execute(
            select(Memo)
            .where(Memo.document_id == document_id)
            .order_by(Memo.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if m is None:
        return None
    return MemoOut(document_id=m.document_id, content=m.content, model=m.model)


@router.post("/documents/{document_id}/strengths_weaknesses", response_model=SWOut)
async def generate_sw(document_id: uuid.UUID, session: SessionDep) -> SWOut:
    doc, chunks = await _load(session, document_id)
    try:
        summaries = await summarise_chunks(chunks)
        result = await _reduce(
            session,
            doc,
            chunks,
            summaries,
            PROMPTS.STRENGTHS_WEAKNESSES_SYSTEM,
            task="structured",
            json_mode=True,
        )
    except Exception as e:
        logger.warning("strengths/weaknesses failed for %s: %s", document_id, e)
        raise HTTPException(503, f"{_LLM_UNAVAILABLE} ({type(e).__name__})") from e

    data = _normalize_sw(extract_json(result.text))
    session.add(
        DocumentAnalysis(
            document_id=document_id,
            kind="strengths_weaknesses",
            content=data,
            model=result.model,
        )
    )
    await session.commit()
    return SWOut(document_id=document_id, content=data, model=result.model)


@router.post("/documents/{document_id}/memo/stream")
async def stream_memo(document_id: uuid.UUID) -> StreamingResponse:
    """NDJSON stream for memo generation. Events:
      {"type": "started", "chunk_count": int}
      {"type": "stage", "stage": "summarise_chunks" | "synthesise"}
      {"type": "chunk_summarised", "ordinal": int, "page": int|null, "summary": str}
      {"type": "memo", "content": str, "model": str, "provider": str}
      {"type": "done"}
      {"type": "error", "message": str}
    """

    def line(ev: dict) -> str:
        return json.dumps(ev) + "\n"

    async def gen() -> AsyncIterator[str]:
        async with new_session() as session:
            try:
                doc, chunks = await _load(session, document_id)
            except HTTPException as e:
                yield line({"type": "error", "message": e.detail})
                return

            yield line({"type": "started", "chunk_count": len(chunks)})
            yield line({"type": "stage", "stage": "summarise_chunks"})
            try:
                summaries = await summarise_chunks(chunks)
            except Exception as e:  # noqa: BLE001 — reported to the client as an event
                logger.warning("chunk summarisation failed: %s", e)
                yield line({"type": "error", "message": str(e)})
                return

            for c in chunks:
                yield line({
                    "type": "chunk_summarised",
                    "ordinal": c.ordinal,
                    "page": (c.page + 1) if c.page is not None else None,
                    "summary": summaries[c.ordinal],
                })

            yield line({"type": "stage", "stage": "synthesise"})
            try:
                result = await _reduce(
                    session, doc, chunks, summaries, PROMPTS.MEMO_SYSTEM, task="narrative"
                )
            except Exception as e:  # noqa: BLE001 — reported to the client as an event
                logger.warning("memo synthesis failed: %s", e)
                yield line({"type": "error", "message": str(e)})
                return

            session.add(Memo(document_id=document_id, content=result.text, model=result.model))
            await session.commit()
            yield line({
                "type": "memo",
                "content": result.text,
                "model": result.model,
                "provider": result.provider,
            })
            yield line({"type": "done"})

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@router.get("/documents/{document_id}/strengths_weaknesses", response_model=SWOut | None)
async def get_latest_sw(document_id: uuid.UUID, session: SessionDep) -> SWOut | None:
    a = (
        await session.execute(
            select(DocumentAnalysis)
            .where(
                DocumentAnalysis.document_id == document_id,
                DocumentAnalysis.kind == "strengths_weaknesses",
            )
            .order_by(DocumentAnalysis.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if a is None:
        return None
    return SWOut(document_id=a.document_id, content=a.content, model=a.model)
