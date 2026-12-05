"""Document upload, listing and deletion.

Upload pipeline: parse (PDF/DOCX) → chunk → contextualise + embed
(:mod:`llm_lawyer.rag.ingest`) → store the original in Supabase Storage →
persist document + chunks + audit event in one transaction. If that commit
fails, the stored blob is deleted so no orphan is left behind.
"""
from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer import audit
from llm_lawyer.db.models import Chunk, Document, Email
from llm_lawyer.db.relevance import production_status
from llm_lawyer.db.session import SessionDep
from llm_lawyer.documents import docx as docx_mod
from llm_lawyer.documents import pdf as pdf_mod
from llm_lawyer.documents import storage
from llm_lawyer.rag import chunker, ingest

router = APIRouter(prefix="/documents", tags=["documents"])

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME_TO_TYPE = {PDF_MIME: "pdf", DOCX_MIME: "docx"}


class EmailPreview(BaseModel):
    """Email body inlined on the Document response when source_type='email'.
    Frontend renders this instead of a PDF viewer for virtual email docs."""
    from_addr: str | None = None
    to_addrs: str | None = None
    subject: str | None = None
    body: str | None = None
    timestamp: str | None = None


class DocumentOut(BaseModel):
    id: uuid.UUID
    case_id: uuid.UUID | None = None
    email_id: uuid.UUID | None = None
    title: str
    author: str | None = None
    source_type: str
    production_type: str = "own"
    storage_path: str
    mime: str | None
    page_count: int | None
    sha256: str | None
    chunk_count: int
    signed_url: str | None = None
    email: EmailPreview | None = None
    created_at: str | None = None
    last_opened_at: str | None = None
    relevancy_label: str | None = None
    # Our production only: whether it goes out (and so gets redaction
    # review), and why not when it doesn't.
    in_production: bool | None = None
    production_note: str | None = None

    @classmethod
    def of(cls, d: Document, chunk_count: int, **extra: object) -> DocumentOut:
        return cls(
            id=d.id,
            case_id=d.case_id,
            email_id=d.email_id,
            title=d.title,
            author=d.author,
            source_type=d.source_type,
            production_type=d.production_type,
            storage_path=d.storage_path,
            mime=d.mime,
            page_count=d.page_count,
            sha256=d.sha256,
            chunk_count=chunk_count,
            created_at=d.created_at.isoformat() if d.created_at else None,
            last_opened_at=d.last_opened_at.isoformat() if d.last_opened_at else None,
            relevancy_label=d.relevancy_label,
            **extra,
        )


class DocumentListOut(BaseModel):
    items: list[DocumentOut]
    limit: int
    offset: int


def _detect_type(content_type: str | None, filename: str) -> tuple[str, str]:
    """Return (source_type, mime) from the declared type, else the extension."""
    if content_type in MIME_TO_TYPE:
        return MIME_TO_TYPE[content_type], content_type
    name = filename.lower()
    if name.endswith(".pdf"):
        return "pdf", PDF_MIME
    if name.endswith(".docx"):
        return "docx", DOCX_MIME
    raise HTTPException(415, f"Unsupported content-type: {content_type}")


def _parse(data: bytes, source_type: str) -> tuple[list[chunker.ParsedBlock], int | None, str | None]:
    """CPU-bound; callers run it in a worker thread."""
    if source_type == "pdf":
        pdf = pdf_mod.parse_pdf(data)
        return pdf.blocks, pdf.page_count, pdf.author
    doc = docx_mod.parse_docx(data)
    return doc.blocks, None, doc.author


async def _chunk_counts(session: AsyncSession, doc_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not doc_ids:
        return {}
    rows = await session.execute(
        select(Chunk.document_id, func.count())
        .where(Chunk.document_id.in_(doc_ids))
        .group_by(Chunk.document_id)
    )
    return dict(rows.tuples().all())


@router.post("", response_model=DocumentOut)
async def upload_document(
    session: SessionDep,
    file: Annotated[UploadFile, File(...)],
    case_id: Annotated[uuid.UUID | None, Form()] = None,
    production_type: Annotated[Literal["own", "opposing"], Form()] = "own",
    email_id: Annotated[uuid.UUID | None, Form(description="Attach to this email (its family)")] = None,
) -> DocumentOut:
    data = await file.read()
    if not data:
        raise HTTPException(400, "Empty file")
    if email_id is not None:
        # An attachment joins its email's family, so it must share the
        # email's matter and production side.
        parent = await session.get(Email, email_id)
        if parent is None or case_id is None or parent.case_id != case_id:
            raise HTTPException(422, "email_id must be an email in the same case")
        if parent.production_type != production_type:
            raise HTTPException(422, "An attachment must have its email's production_type")

    source_type, mime = _detect_type(file.content_type, file.filename or "")
    sha = hashlib.sha256(data).hexdigest()
    doc_id = uuid.uuid4()
    filename = file.filename or f"{doc_id}.{source_type}"
    storage_path = f"{doc_id}/{filename}"

    try:
        blocks, page_count, author = await asyncio.to_thread(_parse, data, source_type)
    except Exception as e:
        raise HTTPException(422, f"Could not parse {source_type.upper()}: {type(e).__name__}") from e
    if not blocks:
        raise HTTPException(422, "No extractable text in document (scanned PDFs need OCR)")

    chunks = chunker.chunk_blocks(blocks)
    if not chunks:
        raise HTTPException(422, "Chunker produced no chunks")

    try:
        prepared = await ingest.prepare_chunks(
            filename, "\n\n".join(b.text for b in blocks), chunks
        )
    except Exception as e:
        raise HTTPException(503, f"Embedding service failed: {type(e).__name__}") from e

    await storage.ensure_bucket()
    try:
        await storage.upload_bytes(storage_path, data, mime)
    except Exception as e:
        raise HTTPException(503, f"Storage upload failed: {type(e).__name__}") from e

    doc = Document(
        id=doc_id,
        case_id=case_id,
        email_id=email_id,
        title=filename,
        author=author,
        source_type=source_type,
        production_type=production_type,
        storage_path=storage_path,
        mime=mime,
        page_count=page_count,
        sha256=sha,
    )
    try:
        session.add(doc)
        await session.flush()
        await ingest.persist_chunks(session, doc_id, prepared)
        await audit.log_event(
            session,
            action="document_uploaded",
            case_id=case_id,
            document_id=doc_id,
            summary=f"{filename} · {len(chunks)} chunks · {production_type}",
            metadata={
                "source_type": source_type,
                "sha256": sha,
                "production_type": production_type,
                "embedding_model": prepared.embeddings.model,
                "email_id": str(email_id) if email_id else None,
            },
        )
        await session.commit()
    except Exception as e:
        await session.rollback()
        await storage.delete_object(storage_path)
        raise HTTPException(
            503, f"Database commit failed; storage rolled back: {type(e).__name__}"
        ) from e

    return DocumentOut.of(doc, len(chunks), signed_url=storage.signed_url(storage_path))


@router.get("", response_model=DocumentListOut)
async def list_documents(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DocumentListOut:
    docs = list(
        (
            await session.execute(
                select(Document).order_by(Document.created_at.desc()).limit(limit).offset(offset)
            )
        ).scalars()
    )
    counts = await _chunk_counts(session, [d.id for d in docs])
    return DocumentListOut(
        items=[DocumentOut.of(d, counts.get(d.id, 0)) for d in docs],
        limit=limit,
        offset=offset,
    )


@router.delete("/{document_id}")
async def delete_document(session: SessionDep, document_id: uuid.UUID) -> dict:
    doc = await session.get(Document, document_id)
    if doc is None:
        raise HTTPException(404, "Not found")
    storage_path, case_id, title = doc.storage_path, doc.case_id, doc.title
    await session.delete(doc)  # chunks, memos, redactions cascade
    await audit.log_event(
        session,
        action="document_deleted",
        case_id=case_id,
        actor="lawyer",
        summary=f"deleted: {title}",
        metadata={"document_id": str(document_id)},
    )
    await session.commit()
    # Virtual email/ paths have no blob. delete_object logs its own failures.
    if storage_path and not storage_path.startswith("email/"):
        await storage.delete_object(storage_path)
    return {"ok": True, "id": str(document_id)}


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(session: SessionDep, document_id: uuid.UUID) -> DocumentOut:
    doc = await session.get(Document, document_id)
    if doc is None:
        raise HTTPException(404, "Not found")
    counts = await _chunk_counts(session, [doc.id])
    produced, note = (
        await production_status(session, doc) if doc.production_type == "own" else (None, None)
    )
    doc.last_opened_at = datetime.now(UTC)
    await session.commit()

    # Email-sourced docs have a virtual storage_path with no blob: skip the
    # signed URL and inline the email body for the frontend to render.
    is_email = doc.source_type == "email" or (doc.storage_path or "").startswith("email/")
    email_preview = None
    if is_email and doc.email_id:
        e = await session.get(Email, doc.email_id)
        if e is not None:
            email_preview = EmailPreview(
                from_addr=e.from_addr,
                to_addrs=e.to_addrs,
                subject=e.subject,
                body=e.body,
                timestamp=e.timestamp.isoformat() if e.timestamp else None,
            )
    return DocumentOut.of(
        doc,
        counts.get(doc.id, 0),
        signed_url=None if is_email else storage.signed_url(doc.storage_path),
        email=email_preview,
        in_production=produced,
        production_note=note,
    )
