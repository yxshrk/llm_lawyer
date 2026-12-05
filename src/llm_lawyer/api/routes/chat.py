"""Grounded, citation-backed chat over a document or a whole case.

Every request must be scoped — to a document, or to a case — and retrieval is
confined to that scope *and* to one side of the matter (own vs opposing) in
the SQL itself, so a chat can never surface another case's chunks or mix
opposing counsel's production into ours.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from llm_lawyer.config import get_settings
from llm_lawyer.db.models import Case, Document
from llm_lawyer.db.session import SessionDep
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import context as ctx
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.rag.retriever import retrieve

router = APIRouter(prefix="/chat", tags=["chat"])

_NO_CONTENT_REPLY = (
    "I don't have any indexed content for this document yet. "
    "Please re-upload or wait for ingestion to finish, then try again."
)


class Citation(BaseModel):
    n: int
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    page: int | None
    bbox: list[float] | None
    score: float
    preview: str


class Usage(BaseModel):
    provider: str = ""
    prompt_tokens: int = 0
    cached_prompt_tokens: int = 0
    completion_tokens: int = 0


class ChatIn(BaseModel):
    message: str = Field(min_length=1)
    conversation_id: uuid.UUID | None = None
    document_id: uuid.UUID | None = None
    case_id: uuid.UUID | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)


class ChatOut(BaseModel):
    conversation_id: uuid.UUID
    reply: str
    model: str
    citations: list[Citation]
    usage: Usage


@router.post("", response_model=ChatOut)
async def chat(body: ChatIn, session: SessionDep) -> ChatOut:
    if not llm_client.configured_providers():
        raise HTTPException(503, "No LLM provider configured (anthropic/openai/gemini/groq)")
    if body.document_id is None and body.case_id is None:
        raise HTTPException(422, "Scope the chat with document_id or case_id")

    # Resolve scope: the document fixes both the case and the production side;
    # a case-wide chat is restricted to our own production.
    case_id = body.case_id
    production_type = "own"
    if body.document_id is not None:
        doc = await session.get(Document, body.document_id)
        if doc is None:
            raise HTTPException(404, "Document not found")
        if case_id is not None and doc.case_id != case_id:
            raise HTTPException(422, "document_id does not belong to case_id")
        case_id = doc.case_id
        production_type = doc.production_type
    elif await session.get(Case, case_id) is None:
        raise HTTPException(404, "Case not found")

    conv = await ctx.get_or_create_conversation(
        session,
        conversation_id=body.conversation_id,
        document_id=body.document_id,
        title=body.message[:60] if body.conversation_id is None else None,
    )
    history = [
        {"role": m.role, "content": m.content} for m in await ctx.load_history(session, conv.id)
    ]

    retrieved = await retrieve(
        session,
        query=body.message,
        top_k=body.top_k or get_settings().retrieval_top_k,
        document_id=body.document_id,
        case_id=case_id,
        production_type=production_type,
    )
    await ctx.append_message(session, conv.id, role="user", content=body.message)

    if not retrieved:
        # An empty index is not an error — tell the user plainly.
        await ctx.append_message(session, conv.id, role="assistant", content=_NO_CONTENT_REPLY)
        await session.commit()
        return ChatOut(
            conversation_id=conv.id, reply=_NO_CONTENT_REPLY, model="", citations=[], usage=Usage()
        )

    memory_ctx = await PROMPTS.load_memory_context(session, case_id)
    messages = PROMPTS.build_chat_messages(
        system_prompt=PROMPTS.render(PROMPTS.CHAT_SYSTEM, memory_ctx),
        history=history,
        context_block=PROMPTS.build_context_block(
            [{"n": i, "page": r.page, "text": r.text} for i, r in enumerate(retrieved, start=1)]
        ),
        question=body.message,
    )

    try:
        result = await llm_client.chat_completion(messages)
    except Exception as e:
        await session.commit()  # keep the user's message
        raise HTTPException(
            503,
            f"Something went wrong contacting the AI — please try again. ({type(e).__name__})",
        ) from e

    usage = Usage(
        provider=result.provider,
        prompt_tokens=result.prompt_tokens,
        cached_prompt_tokens=result.cached_prompt_tokens,
        completion_tokens=result.completion_tokens,
    )
    await ctx.append_message(
        session,
        conv.id,
        role="assistant",
        content=result.text,
        metadata={
            **usage.model_dump(),
            "model": result.model,
            "citations": [
                {"n": i, "chunk_id": str(r.chunk_id)} for i, r in enumerate(retrieved, start=1)
            ],
        },
    )
    await session.commit()

    return ChatOut(
        conversation_id=conv.id,
        reply=result.text,
        model=result.model,
        citations=[
            Citation(
                n=i,
                chunk_id=r.chunk_id,
                document_id=r.document_id,
                page=r.page,
                bbox=r.bbox,
                score=r.score,
                preview=r.text[:200],
            )
            for i, r in enumerate(retrieved, start=1)
        ],
        usage=usage,
    )
