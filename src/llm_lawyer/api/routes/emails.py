import hashlib
import logging
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer import audit
from llm_lawyer.db.models import Case, Document, Email
from llm_lawyer.db.session import SessionDep
from llm_lawyer.rag import chunker, ingest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/cases/{case_id}/emails", tags=["emails"])


class EmailIn(BaseModel):
    from_addr: str | None = None
    to_addrs: str | None = None
    subject: str | None = None
    body: str | None = None
    timestamp: datetime | None = None
    production_type: Literal["own", "opposing"] = "own"


class AttachmentOut(BaseModel):
    id: uuid.UUID
    title: str
    source_type: str


class EmailOut(BaseModel):
    id: uuid.UUID
    case_id: uuid.UUID
    from_addr: str | None
    to_addrs: str | None
    subject: str | None
    body: str | None
    timestamp: datetime | None
    production_type: str = "own"
    created_at: datetime
    attachments: list[AttachmentOut] = []


@router.post("", response_model=EmailOut)
async def create_email(
    case_id: uuid.UUID, body: EmailIn, session: SessionDep
) -> EmailOut:
    c = await session.get(Case, case_id)
    if c is None:
        raise HTTPException(404, "Case not found")
    e = Email(
        case_id=case_id,
        from_addr=body.from_addr,
        to_addrs=body.to_addrs,
        subject=body.subject,
        body=body.body,
        timestamp=body.timestamp,
        production_type=body.production_type,
    )
    session.add(e)
    await session.flush()
    # Also materialize as a Document so this email flows into Pipeline 1+2.
    try:
        await _materialize_email_as_document(session, e)
    except Exception as ex:
        logger.warning("auto-materialize failed for new email %s: %s", e.id, ex)
    await session.commit()
    return EmailOut(
        id=e.id,
        case_id=e.case_id,
        from_addr=e.from_addr,
        to_addrs=e.to_addrs,
        subject=e.subject,
        body=e.body,
        timestamp=e.timestamp,
        production_type=e.production_type,
        created_at=e.created_at,
    )


@router.get("", response_model=list[EmailOut])
async def list_emails(
    case_id: uuid.UUID,
    session: SessionDep,
    production_type: str | None = None,
) -> list[EmailOut]:
    stmt = (
        select(Email)
        .where(Email.case_id == case_id)
        .order_by(Email.timestamp.desc().nulls_last(), Email.created_at.desc())
    )
    if production_type in {"own", "opposing"}:
        stmt = stmt.where(Email.production_type == production_type)
    rows = (await session.execute(stmt)).scalars().all()
    if not rows:
        return []

    # Single follow-up query groups attachments by email_id — replaces the
    # N+1 loop that was blowing page-load latency to several seconds.
    email_ids = [e.id for e in rows]
    # The email's own body is materialised as a Document too; it is the
    # parent of the family, not an attachment.
    atts_rows = (
        await session.execute(
            select(Document).where(
                Document.email_id.in_(email_ids), Document.source_type != "email"
            )
        )
    ).scalars().all()
    atts_by_email: dict[uuid.UUID, list[Document]] = {}
    for a in atts_rows:
        atts_by_email.setdefault(a.email_id, []).append(a)

    return [
        EmailOut(
            id=e.id,
            case_id=e.case_id,
            from_addr=e.from_addr,
            to_addrs=e.to_addrs,
            subject=e.subject,
            body=e.body,
            timestamp=e.timestamp,
            production_type=e.production_type,
            created_at=e.created_at,
            attachments=[
                AttachmentOut(id=a.id, title=a.title, source_type=a.source_type)
                for a in atts_by_email.get(e.id, [])
            ],
        )
        for e in rows
    ]


def _email_to_text(e: Email) -> str:
    """Flatten an email into a text blob that can be chunked+embedded."""
    parts = [
        f"From: {e.from_addr or '(unknown)'}",
        f"To: {e.to_addrs or '(unknown)'}",
        f"Subject: {e.subject or '(no subject)'}",
        f"Date: {e.timestamp.isoformat() if e.timestamp else '(unknown)'}",
        "",
        (e.body or "(no body)").strip(),
    ]
    return "\n".join(parts)


async def _materialize_email_as_document(
    session: AsyncSession, email: Email
) -> Document | None:
    """Create a Document backed by an email so it flows through the same
    redaction / Q&A / opposing pipelines as uploads. Idempotent — returns the
    existing Document if there is one. Returns None if embedding fails."""
    existing = (
        await session.execute(select(Document).where(Document.email_id == email.id))
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    text = _email_to_text(email)
    chunks = chunker.chunk_blocks([chunker.ParsedBlock(page=0, text=text, bbox=None)])
    if not chunks:
        return None
    try:
        prepared = await ingest.prepare_chunks(email.subject or "(no subject)", text, chunks)
    except Exception as ex:  # noqa: BLE001 — the email row is still saved; materialise later
        logger.warning("embed failed for email %s: %s", email.id, ex)
        return None

    title = f"{(email.subject or '(no subject)')[:140]} · {email.from_addr or 'unknown'}"
    doc = Document(
        case_id=email.case_id,
        email_id=email.id,
        title=title[:512],
        source_type="email",
        production_type=email.production_type,
        storage_path=f"email/{email.id}",  # virtual path; nothing stored in blob
        mime="text/plain",
        page_count=1,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )
    session.add(doc)
    await session.flush()
    await ingest.persist_chunks(session, doc.id, prepared)
    return doc


@router.post("/{email_id}/materialize")
async def materialize_email(
    case_id: uuid.UUID, email_id: uuid.UUID, session: SessionDep
) -> dict:
    e = await session.get(Email, email_id)
    if e is None or e.case_id != case_id:
        raise HTTPException(404, "Email not found")
    doc = await _materialize_email_as_document(session, e)
    if doc is None:
        raise HTTPException(503, "Could not materialize — embedding service unavailable")
    await session.commit()
    return {"email_id": str(email_id), "document_id": str(doc.id)}


@router.post("/materialize_all")
async def materialize_all_emails(
    case_id: uuid.UUID,
    session: SessionDep,
    production_type: Literal["own", "opposing"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict:
    """Backfill: for every email in the case (optionally filtered by side),
    create a Document if one doesn't already exist. Returns counts.
    `limit` caps the number processed in one call to stay polite with Voyage."""
    stmt = select(Email).where(Email.case_id == case_id)
    if production_type in {"own", "opposing"}:
        stmt = stmt.where(Email.production_type == production_type)
    rows = (await session.execute(stmt.limit(limit))).scalars().all()
    created = 0
    skipped = 0
    for e in rows:
        doc = await _materialize_email_as_document(session, e)
        if doc is None:
            skipped += 1
        else:
            created += 1
    await session.commit()
    return {"processed": len(rows), "created_or_existing": created, "skipped": skipped}


@router.delete("/{email_id}")
async def delete_email(
    case_id: uuid.UUID, email_id: uuid.UUID, session: SessionDep
) -> dict:
    e = await session.get(Email, email_id)
    if e is None or e.case_id != case_id:
        raise HTTPException(404, "Email not found")
    await session.delete(e)
    await audit.log_event(
        session,
        action="email_deleted",
        case_id=case_id,
        target_type="email",
        target_id=str(email_id),
        summary=f"deleted email: {(e.subject or '(no subject)')[:80]}",
    )
    await session.commit()
    return {"ok": True}
