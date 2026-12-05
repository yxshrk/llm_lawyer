"""Cases (matters) and their Case Context Memo entries."""
from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer.db.models import Case, Document, Memory
from llm_lawyer.db.relevance import latest_rubric, relevant_families
from llm_lawyer.db.session import SessionDep

router = APIRouter(prefix="/cases", tags=["cases"])


class CaseIn(BaseModel):
    name: str = Field(min_length=1, max_length=512)
    client_name: str | None = None
    matter_type: str | None = None
    description: str | None = None


class CaseOut(BaseModel):
    id: uuid.UUID
    name: str
    client_name: str | None
    matter_type: str | None
    description: str | None
    document_count: int = 0
    memory_count: int = 0


class MemoryIn(BaseModel):
    kind: str = Field(min_length=1, max_length=64)
    content: str


class MemoryOut(BaseModel):
    id: uuid.UUID
    case_id: uuid.UUID
    kind: str
    content: str


@router.post("", response_model=CaseOut)
async def create_case(body: CaseIn, session: SessionDep) -> CaseOut:
    case = Case(
        name=body.name,
        client_name=body.client_name,
        matter_type=body.matter_type,
        description=body.description,
    )
    session.add(case)
    await session.commit()
    return _case_out(case)


async def _counts(
    session: AsyncSession, case_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    """(document_count, memory_count) per case in two grouped queries."""
    if not case_ids:
        return {}
    docs = dict(
        (
            await session.execute(
                select(Document.case_id, func.count())
                .where(Document.case_id.in_(case_ids))
                .group_by(Document.case_id)
            )
        ).tuples().all()
    )
    mems = dict(
        (
            await session.execute(
                select(Memory.case_id, func.count())
                .where(Memory.case_id.in_(case_ids))
                .group_by(Memory.case_id)
            )
        ).tuples().all()
    )
    return {cid: (docs.get(cid, 0), mems.get(cid, 0)) for cid in case_ids}


def _case_out(c: Case, counts: tuple[int, int] = (0, 0)) -> CaseOut:
    return CaseOut(
        id=c.id,
        name=c.name,
        client_name=c.client_name,
        matter_type=c.matter_type,
        description=c.description,
        document_count=counts[0],
        memory_count=counts[1],
    )


@router.get("", response_model=list[CaseOut])
async def list_cases(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[CaseOut]:
    rows = list(
        (await session.execute(select(Case).order_by(Case.created_at.desc()).limit(limit))).scalars()
    )
    counts = await _counts(session, [c.id for c in rows])
    return [_case_out(c, counts[c.id]) for c in rows]


@router.get("/{case_id}", response_model=CaseOut)
async def get_case(case_id: uuid.UUID, session: SessionDep) -> CaseOut:
    c = await session.get(Case, case_id)
    if c is None:
        raise HTTPException(404, "Case not found")
    return _case_out(c, (await _counts(session, [c.id]))[c.id])


@router.get("/{case_id}/memories", response_model=list[MemoryOut])
async def list_memories(case_id: uuid.UUID, session: SessionDep) -> list[MemoryOut]:
    rows = (
        await session.execute(
            select(Memory)
            .where(Memory.case_id == case_id)
            .order_by(Memory.kind, Memory.created_at)
        )
    ).scalars().all()
    return [
        MemoryOut(id=m.id, case_id=m.case_id, kind=m.kind, content=m.content)
        for m in rows
    ]


@router.post("/{case_id}/memories", response_model=MemoryOut)
async def create_memory(
    case_id: uuid.UUID, body: MemoryIn, session: SessionDep
) -> MemoryOut:
    c = await session.get(Case, case_id)
    if c is None:
        raise HTTPException(404, "Case not found")
    m = Memory(case_id=case_id, kind=body.kind, content=body.content)
    session.add(m)
    await session.commit()
    return MemoryOut(id=m.id, case_id=m.case_id, kind=m.kind, content=m.content)


@router.put("/{case_id}/memories/{memory_id}", response_model=MemoryOut)
async def update_memory(
    case_id: uuid.UUID,
    memory_id: uuid.UUID,
    body: MemoryIn,
    session: SessionDep,
) -> MemoryOut:
    m = await session.get(Memory, memory_id)
    if m is None or m.case_id != case_id:
        raise HTTPException(404, "Memory not found")
    m.kind = body.kind
    m.content = body.content
    await session.commit()
    return MemoryOut(id=m.id, case_id=m.case_id, kind=m.kind, content=m.content)


@router.delete("/{case_id}/memories/{memory_id}")
async def delete_memory(
    case_id: uuid.UUID, memory_id: uuid.UUID, session: SessionDep
) -> dict:
    m = await session.get(Memory, memory_id)
    if m is None or m.case_id != case_id:
        raise HTTPException(404, "Memory not found")
    await session.delete(m)
    await session.commit()
    return {"ok": True}


@router.get("/{case_id}/documents")
async def list_case_documents(
    case_id: uuid.UUID,
    session: SessionDep,
    production_type: Literal["own", "opposing"] | None = None,
) -> list[dict]:
    stmt = (
        select(Document)
        .where(Document.case_id == case_id)
        .order_by(Document.created_at.desc())
    )
    if production_type is not None:
        stmt = stmt.where(Document.production_type == production_type)
    rows = (await session.execute(stmt)).scalars().all()
    current = await latest_rubric(session, case_id)
    families = await relevant_families(session, case_id)
    return [
        {
            "id": str(d.id),
            "title": d.title,
            "author": d.author,
            "source_type": d.source_type,
            "production_type": d.production_type,
            "page_count": d.page_count,
            "email_id": str(d.email_id) if d.email_id else None,
            "relevancy_label": d.relevancy_label,
            "relevancy_score": d.relevancy_score,
            "relevancy_reasoning": d.relevancy_reasoning,
            "relevancy_issues": d.relevancy_issues or [],
            "relevancy_evidence": d.relevancy_evidence or [],
            "relevancy_source": d.relevancy_source,
            "relevancy_signals": d.relevancy_signals,
            "relevancy_basis_id": str(d.relevancy_basis_id) if d.relevancy_basis_id else None,
            # Not relevant on its own, but produced with a relevant family member.
            "relevancy_family_relevant": (
                d.production_type == "own"
                and d.relevancy_label != "relevant"
                and d.email_id in families
            ),
            # An AI decision made under an older rubric version (or none).
            "relevancy_stale": (
                d.relevancy_source in ("ai", "duplicate")
                and (current is None or d.relevancy_rubric_id != current.id)
            ),
            "relevancy_classified_at": (
                d.relevancy_classified_at.isoformat() if d.relevancy_classified_at else None
            ),
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "last_opened_at": d.last_opened_at.isoformat() if d.last_opened_at else None,
        }
        for d in rows
    ]
