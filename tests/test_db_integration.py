"""Integration tests against a real, migrated Postgres + pgvector.

Run with ``TEST_DATABASE_URL=postgresql+asyncpg://… pytest -m db`` after
``alembic upgrade head`` (CI does both). LLM and embedding providers are
replaced with deterministic fakes; everything else — SQL, triggers, the
FastAPI app, transactions — is real.
"""
from __future__ import annotations

import json
import os
import uuid

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from llm_lawyer import audit
from llm_lawyer.db.models import AuditEvent, Case, Chunk, Document, Redaction
from llm_lawyer.db.session import get_engine, new_session
from llm_lawyer.llm.client import ChatResult
from llm_lawyer.rag import retriever

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set"
    ),
]

DIM = 1024
VOYAGE, OPENAI = "voyage-law-2", "text-embedding-3-small"
CHUNK_TEXT = "From: Jane Doe. SSN on file: 987-65-4321. Please advise on settlement."


def onehot(i: int) -> list[float]:
    v = [0.0] * DIM
    v[i] = 1.0
    return v


@pytest.fixture
async def db(settings):
    yield
    await get_engine().dispose()


@pytest.fixture
async def case_id(db):
    """A scratch case; deleting it at teardown cascades everything (including,
    by design, its audit trail)."""
    async with new_session() as s:
        case = Case(name=f"test {uuid.uuid4().hex[:8]}")
        s.add(case)
        await s.commit()
        cid = case.id
    yield cid
    async with new_session() as s:
        await s.delete(await s.get(Case, cid))
        await s.commit()


async def _make_doc(case_id, *, production_type="own", chunks=((CHUNK_TEXT, VOYAGE, 0),),
                    relevancy_label=None):
    async with new_session() as s:
        doc = Document(
            case_id=case_id,
            title="email.txt",
            source_type="email",
            storage_path=f"email/{uuid.uuid4()}",
            production_type=production_type,
            relevancy_label=relevancy_label,
        )
        s.add(doc)
        await s.flush()
        for ordinal, (body, model, axis) in enumerate(chunks):
            s.add(Chunk(document_id=doc.id, ordinal=ordinal, page=0, text=body,
                        embedding=onehot(axis), embedding_model=model))
        await s.commit()
        return doc.id


async def _audit_rows(case_id) -> list[AuditEvent]:
    async with new_session() as s:
        return list((await s.execute(
            select(AuditEvent).where(AuditEvent.case_id == case_id)
        )).scalars())


# --------------------------------------------------------------------------
# Append-only audit trail
# --------------------------------------------------------------------------

async def _one_event(case_id, document_id=None) -> uuid.UUID:
    async with new_session() as s:
        await audit.log_event(s, action="test_event", case_id=case_id,
                              document_id=document_id, summary="original")
        await s.commit()
    return (await _audit_rows(case_id))[-1].id


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_events SET summary = 'rewritten' WHERE id = :id",
        "DELETE FROM audit_events WHERE id = :id",
        "TRUNCATE audit_events",
    ],
)
async def test_audit_rows_cannot_be_rewritten(case_id, statement):
    event_id = await _one_event(case_id)
    async with new_session() as s:
        with pytest.raises(DBAPIError, match="append-only"):
            await s.execute(text(statement), {"id": event_id})
        await s.rollback()
    [row] = await _audit_rows(case_id)
    assert row.summary == "original"


async def test_document_delete_nulls_document_id_and_nothing_else(case_id):
    doc_id = await _make_doc(case_id)
    await _one_event(case_id, document_id=doc_id)
    async with new_session() as s:
        await s.delete(await s.get(Document, doc_id))
        await s.commit()
    [row] = await _audit_rows(case_id)
    assert row.document_id is None
    assert row.summary == "original" and row.action == "test_event"


async def test_optional_audit_failure_does_not_roll_back_the_action(case_id):
    async with new_session() as s:
        case = await s.get(Case, case_id)
        case.description = "updated"
        # actor is VARCHAR(128): this insert fails inside its savepoint.
        await audit.log_event(s, action="bad", case_id=case_id, actor="x" * 500)
        await s.commit()
    async with new_session() as s:
        assert (await s.get(Case, case_id)).description == "updated"
    assert await _audit_rows(case_id) == []


async def test_required_audit_failure_refuses_the_action(case_id):
    async with new_session() as s:
        case = await s.get(Case, case_id)
        case.description = "should not persist"
        with pytest.raises(DBAPIError):
            await audit.log_event(s, action="bad", case_id=case_id, actor="x" * 500,
                                  required=True)
        await s.rollback()
    async with new_session() as s:
        assert (await s.get(Case, case_id)).description is None


# --------------------------------------------------------------------------
# Retrieval: scope in SQL, one embedding space per comparison
# --------------------------------------------------------------------------

async def test_retrieval_compares_each_chunk_only_with_its_own_model(case_id, monkeypatch):
    doc_id = await _make_doc(case_id, chunks=(
        ("voyage chunk aligned with the query", VOYAGE, 1),
        ("voyage chunk orthogonal to the query", VOYAGE, 2),
        # Same axis as the Voyage query vector — under a naive single-space
        # comparison this would wrongly score a perfect 1.0.
        ("openai chunk", OPENAI, 1),
    ))
    other_case_doc = await _make_doc(None, chunks=(("other case", VOYAGE, 1),))
    query_vectors = {VOYAGE: onehot(1), OPENAI: onehot(5)}

    async def fake_embed_query(text_, *, model=None):
        return query_vectors[model], model

    monkeypatch.setattr(retriever, "embed_query", fake_embed_query)
    async with new_session() as s:
        hits = await retriever.retrieve(s, "q", top_k=5, case_id=case_id,
                                        production_type="own", use_reranker=False)
    by_text = {h.text: h.score for h in hits}
    assert by_text["voyage chunk aligned with the query"] == pytest.approx(1.0)
    assert by_text["voyage chunk orthogonal to the query"] == pytest.approx(0.0)
    assert by_text["openai chunk"] == pytest.approx(0.0)  # scored against the OpenAI query
    assert "other case" not in by_text and all(h.document_id == doc_id for h in hits)

    async with new_session() as s:
        await s.delete(await s.get(Document, other_case_doc))
        await s.commit()


async def test_retrieval_respects_production_side(case_id, monkeypatch):
    await _make_doc(case_id, production_type="opposing", chunks=(("theirs", VOYAGE, 1),))

    async def fake_embed_query(text_, *, model=None):
        return onehot(1), model

    monkeypatch.setattr(retriever, "embed_query", fake_embed_query)
    async with new_session() as s:
        assert await retriever.retrieve(s, "q", case_id=case_id, production_type="own") == []


# --------------------------------------------------------------------------
# API: redaction pipeline + review, end to end with a scripted LLM
# --------------------------------------------------------------------------

@pytest.fixture
async def api(db):
    from llm_lawyer.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
def scripted_llm(monkeypatch):
    from llm_lawyer.api.routes import redactions

    async def fake_chat(messages, **kwargs):
        return ChatResult(
            text=json.dumps([
                {"chunk_ordinal": 0, "span": "SSN on file: 987-65-4321", "label": "pii",
                 "confidence": 0.97, "reasoning": "SSN."},
                {"chunk_ordinal": 0, "span": "DOB: 1970-01-01", "label": "PII",
                 "confidence": 0.9, "reasoning": "Hallucinated — not in the text."},
            ]),
            provider="openai", model="fake", prompt_tokens=0, cached_prompt_tokens=0,
            completion_tokens=0,
        )

    monkeypatch.setattr(redactions.llm_client, "chat_completion", fake_chat)


async def test_redaction_run_verifies_spans_and_review_is_audited(case_id, api, scripted_llm):
    doc_id = await _make_doc(case_id, relevancy_label="relevant")

    run = (await api.post(f"/documents/{doc_id}/redactions/run")).json()
    assert run["created"] == 1 and run["rejected_spans"] == 1

    [red] = (await api.get(f"/documents/{doc_id}/redactions")).json()
    assert red["text_span"] == "SSN on file: 987-65-4321"
    assert red["label"] == "PII" and red["status"] == "pending"

    bad = await api.patch(f"/redactions/{red['id']}",
                          json={"status": "modified", "modified_span": "not in the document"})
    assert bad.status_code == 422

    ok = await api.patch(f"/redactions/{red['id']}",
                         json={"status": "modified", "modified_span": "987-65-4321"})
    assert ok.status_code == 200 and ok.json()["modified_span"] == "987-65-4321"

    [event] = [e for e in await _audit_rows(case_id) if e.action == "redaction_modified"]
    assert event.event_metadata["previous_status"] == "pending"
    assert event.event_metadata["modified_span"] == "987-65-4321"


async def test_stream_and_run_share_verification(case_id, api, scripted_llm):
    doc_id = await _make_doc(case_id, relevancy_label="relevant")
    async with api.stream("POST", f"/documents/{doc_id}/redactions/stream") as resp:
        events = [json.loads(line) async for line in resp.aiter_lines() if line]
    done = next(e for e in events if e["type"] == "batch_done")
    assert done["created"] == 1 and done["rejected"] == 1
    assert events[-1] == {"type": "done", "total": 1}


async def test_redactions_refuse_opposing_production(case_id, api, scripted_llm):
    doc_id = await _make_doc(case_id, production_type="opposing")
    assert (await api.post(f"/documents/{doc_id}/redactions/run")).status_code == 409
    async with new_session() as s:
        assert (await s.execute(
            select(Redaction).where(Redaction.document_id == doc_id)
        )).first() is None


async def test_chat_requires_a_scope(api):
    resp = await api.post("/chat", json={"message": "anything privileged?"})
    assert resp.status_code == 422
