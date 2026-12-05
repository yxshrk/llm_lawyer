"""Every product pipeline, driven through the real FastAPI app and database.

Only the network edges are faked — the LLM (a scripted responder keyed on
which system prompt it receives), the embedding providers (deterministic
bag-of-words vectors), the reranker and Supabase Storage. Routing,
validation, SQL, transactions, triggers and streaming are all real.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import uuid

import docx
import httpx
import pytest

from llm_lawyer.db.models import Case
from llm_lawyer.db.session import get_engine, new_session
from llm_lawyer.documents import storage
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.llm.client import ChatResult
from llm_lawyer.rag import embeddings, reranker

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set"
    ),
]

SSN = "SSN on file: 412-67-3901"


def _bow_vector(text: str, dim: int = 1024) -> list[float]:
    v = [0.0] * dim
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        v[int(hashlib.md5(word.encode()).hexdigest(), 16) % dim] += 1.0
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


def _numbers(pattern: str, text: str) -> list[int]:
    return [int(n) for n in re.findall(pattern, text, flags=re.MULTILINE)]


def scripted_llm(messages: list[dict]) -> str:
    system, user = messages[0]["content"], messages[-1]["content"]
    if "context strings for" in system:  # contextualizer
        return json.dumps({str(o): "Email about the incident." for o in _numbers(r"^\[(\d+)\]", user)})
    if system == PROMPTS.CHUNK_SUMMARISER_SYSTEM:
        return json.dumps({str(o): f"Summary of {o}." for o in _numbers(r"^\[(\d+)\]", user)})
    if "Identify spans" in system:  # redaction
        ordinals = _numbers(r"\[chunk_ordinal=(\d+)", user)
        return json.dumps([{"chunk_ordinal": ordinals[0], "span": SSN, "label": "PII",
                            "confidence": 0.98, "reasoning": "SSN."}] if SSN in user else [])
    if "aggressive federal judge" in system:
        return json.dumps({"challenge_question": "Why redact this?", "suggested_answer": "PII.",
                           "legal_basis": "FRCP 5.2", "risk_flag": ""})
    if "first-pass document reviewer" in system:
        return json.dumps({"label": "relevant", "issues": ["I1"], "confidence": 0.9,
                           "evidence": [{"quote": "Incident report on the October breach",
                                         "issue": "I1"}],
                           "reasoning": "Reports the breach."})
    if "litigation strategist" in system:
        return json.dumps({"strengths": [{"point": "Timeline", "detail": "Clear.", "citations": [0],
                                          "confidence": 0.8}], "weaknesses": []})
    if "defective redactions" in system:
        return json.dumps([{"chunk_ordinal": 0, "redacted_passage": "[REDACTED]",
                            "challenge": "Waived.", "strength": "strong"}])
    if "for gaps" in system:
        return json.dumps({"gaps": [{"expected_topic": "Logs", "gap_description": "No logs.",
                                     "significance": "High", "recommended_action": "Request."}]})
    if "strategic case brief" in system:
        return "## Overall Posture\n**DEFENSIBLE**\n\n" + "The privilege position holds. " * 20
    if "attorney memo" in system:
        return "**Document purpose** — incident report [#0]."
    if "LLM Lawyer" in system:
        return "The SSN appears in the report [#1]."
    raise AssertionError(f"unscripted prompt: {system[:80]!r}")


@pytest.fixture
async def api(settings, monkeypatch):
    calls: list[str] = []

    async def fake_chat(messages, **kwargs):
        calls.append(messages[0]["content"][:40])
        return ChatResult(scripted_llm(messages), "openai", "fake-model", 100, 64, 10)

    monkeypatch.setattr(llm_client, "chat_completion", fake_chat)
    monkeypatch.setattr(embeddings, "_embed_voyage", lambda texts, _t: [_bow_vector(t) for t in texts])
    monkeypatch.setattr(reranker, "_rerank_sync", lambda q, docs: [(i, 0.0) for i in range(len(docs))])

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(storage, "ensure_bucket", noop)
    monkeypatch.setattr(storage, "upload_bytes", noop)
    monkeypatch.setattr(storage, "delete_object", noop)
    monkeypatch.setattr(storage, "signed_url", lambda path, expires_in=3600: "https://signed.test")

    from llm_lawyer.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        c.llm_calls = calls  # type: ignore[attr-defined]
        yield c
    await get_engine().dispose()


async def _ndjson(api, path: str) -> list[dict]:
    async with api.stream("POST", path) as resp:
        assert resp.status_code == 200, path
        return [json.loads(line) async for line in resp.aiter_lines() if line]


def _docx_bytes() -> bytes:
    d = docx.Document()
    d.add_paragraph("Incident report on the October breach.")
    d.add_paragraph(f"Employee record. {SSN}. Contact HR.")
    table = d.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Server"
    table.rows[0].cells[1].text = "db-prod-02"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


async def test_full_product_flow(api):
    cid = (await api.post("/cases", json={"name": "Acme v. Widget"})).json()["id"]
    try:
        await _run_flow(api, cid)
    finally:
        # There's no case-delete endpoint; remove the scratch matter directly.
        async with new_session() as s:
            await s.delete(await s.get(Case, uuid.UUID(cid)))
            await s.commit()


async def _run_flow(api, cid: str) -> None:
    await api.post(f"/cases/{cid}/memories",
                   json={"kind": "key_legal_issues", "content": "Data breach; employee PII"})
    assert (await api.get(f"/cases/{cid}")).json()["memory_count"] == 1

    # --- ingest: upload (DOCX incl. a table) + an email, both indexed ---
    up = await api.post(
        "/documents",
        files={"file": ("report.docx", _docx_bytes(),
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        data={"case_id": cid},
    )
    assert up.status_code == 200, up.text
    doc = up.json()
    assert doc["chunk_count"] >= 1 and doc["signed_url"] == "https://signed.test"
    doc_id = doc["id"]

    email = await api.post(f"/cases/{cid}/emails", json={
        "from_addr": "ciso@acme.test", "subject": "Breach update",
        "body": "Logs attached.", "production_type": "opposing"})
    assert email.status_code == 200, email.text

    listed = (await api.get("/documents")).json()["items"]
    assert any(d["id"] == doc_id and d["chunk_count"] == doc["chunk_count"] for d in listed)
    opposing = (await api.get(f"/cases/{cid}/documents", params={"production_type": "opposing"})).json()
    assert len(opposing) == 1
    opp_id = opposing[0]["id"]

    # --- relevance review against the saved rubric (own docs only) ---
    rubric = {"issues": [{"id": "I1", "title": "The October breach"}]}
    assert (await api.put(f"/cases/{cid}/rubric", json=rubric)).status_code == 200
    rel = await _ndjson(api, f"/cases/{cid}/relevancy/stream")
    scored = [e for e in rel if e["type"] == "doc"]
    assert [e["document_id"] for e in scored] == [doc_id] and scored[0]["label"] == "relevant"
    assert scored[0]["evidence"][0]["quote"] == "Incident report on the October breach"

    # --- redactions: stream, verify, accept ---
    events = await _ndjson(api, f"/documents/{doc_id}/redactions/stream")
    [red] = [e["redaction"] for e in events if e["type"] == "redaction"]
    assert red["text_span"] == SSN
    accepted = await api.patch(f"/redactions/{red['id']}", json={"status": "accepted"})
    assert accepted.status_code == 200

    # --- adversarial Q&A over accepted redactions ---
    qa = await _ndjson(api, f"/cases/{cid}/qa/run")
    [challenge] = [e["challenge"] for e in qa if e["type"] == "challenge"]
    assert challenge["redaction"]["text_span"] == SSN
    reviewed = await api.patch(f"/redaction_challenges/{challenge['id']}",
                               json={"lawyer_status": "prepared"})
    assert reviewed.status_code == 200 and reviewed.json()["lawyer_status"] == "prepared"

    # --- map-reduce memo + strengths/weaknesses ---
    memo_events = await _ndjson(api, f"/documents/{doc_id}/memo/stream")
    assert {e["type"] for e in memo_events} >= {"chunk_summarised", "memo", "done"}
    assert (await api.get(f"/documents/{doc_id}/memo")).json()["content"].startswith("**Document purpose")
    sw = await api.post(f"/documents/{doc_id}/strengths_weaknesses")
    assert sw.status_code == 200 and sw.json()["content"]["strengths"][0]["point"] == "Timeline"

    # --- grounded chat, scoped, with cache-friendly ordering ---
    chat = await api.post("/chat", json={"message": "Is there an SSN?", "document_id": doc_id})
    assert chat.status_code == 200, chat.text
    body = chat.json()
    assert body["citations"] and body["usage"]["cached_prompt_tokens"] == 64
    follow_up = await api.post("/chat", json={"message": "Where?", "document_id": doc_id,
                                              "conversation_id": body["conversation_id"]})
    assert follow_up.status_code == 200

    # --- opposing counsel review is isolated to their production ---
    opp = await _ndjson(api, f"/documents/{opp_id}/opposing_review/stream?enable_web_search=false")
    assert opp[-1] == {"type": "done", "challenges": 1, "gaps": 1}
    wrong_side = await _ndjson(api, f"/documents/{doc_id}/opposing_review/stream?enable_web_search=false")
    assert wrong_side[0]["type"] == "error"

    # --- consolidated brief + PDF + audit export ---
    brief = await _ndjson(api, f"/cases/{cid}/consolidated/stream")
    assert any(e["type"] == "brief" for e in brief)
    pdf = await api.get(f"/cases/{cid}/consolidated.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")

    csv_text = (await api.get(f"/cases/{cid}/audit.csv")).text
    for action in ("document_uploaded", "relevancy_classified", "redaction_accepted",
                   "qa_prepared", "opposing_review_run", "consolidated_brief_run"):
        assert action in csv_text, action

    # --- deletion is audited, and the trail survives it ---
    assert (await api.delete(f"/documents/{doc_id}")).status_code == 200
    audit_rows = (await api.get(f"/cases/{cid}/audit")).json()
    assert audit_rows[0]["action"] == "document_deleted"
    assert any(r["action"] == "redaction_accepted" for r in audit_rows)


async def test_upload_can_attach_a_file_to_an_email(api):
    cid = (await api.post("/cases", json={"name": "Attachments"})).json()["id"]
    try:
        email = (await api.post(f"/cases/{cid}/emails", json={
            "from_addr": "ciso@acme.test", "subject": "Report attached", "body": "See attached."
        })).json()
        up = await api.post(
            "/documents",
            files={"file": ("report.docx", _docx_bytes(),
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"case_id": cid, "email_id": email["id"]},
        )
        assert up.status_code == 200, up.text
        assert up.json()["email_id"] == email["id"]
        [listed] = (await api.get(f"/cases/{cid}/emails")).json()
        assert [a["title"] for a in listed["attachments"]] == ["report.docx"]
    finally:
        async with new_session() as s:
            await s.delete(await s.get(Case, uuid.UUID(cid)))
            await s.commit()
