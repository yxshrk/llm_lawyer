"""Relevance review through the real app and database.

The LLM is a per-test script (``llm.reply``); embeddings are deterministic
bag-of-words vectors. Everything else (routing, SQL, transactions, the audit
triggers) is real.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
from collections.abc import Callable

import httpx
import pytest
from sqlalchemy import select

from llm_lawyer.db.models import AuditEvent, Case, Chunk, Document
from llm_lawyer.db.session import get_engine, new_session
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm.client import ChatResult
from llm_lawyer.rag import embeddings

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set"
    ),
]

RUBRIC = {
    "issues": [
        {"id": "I1", "title": "Diversion of funds",
         "description": "Moves, hides or discusses the missing $25.1M.",
         "key_terms": ["Da Vinci", "transfer"]},
        {"id": "I2", "title": "Computer intrusion", "key_terms": ["virus", "worm"]},
    ],
    "key_people": [{"name": "Eugene Belford", "identifiers": ["ebelford@ellingson.com"]}],
    "date_from": "1995-10-15",
    "date_to": "1995-10-25",
    "key_terms": ["Gibson"],
    "not_relevant": ["Personal travel and social plans"],
}


def _bow_vector(text: str, dim: int = 1024) -> list[float]:
    v = [0.0] * dim
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        v[int(hashlib.md5(word.encode()).hexdigest(), 16) % dim] += 1.0
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


class ScriptedLLM:
    """``reply(messages) -> str`` is set per test; every call is recorded."""

    def __init__(self) -> None:
        self.reply: Callable[[list[dict]], str] = self._default
        self.calls: list[list[dict]] = []

    @staticmethod
    def _default(messages: list[dict]) -> str:
        system = messages[0]["content"]
        if "context strings for" in system:  # contextualizer at ingest
            ordinals = re.findall(r"^\[(\d+)\]", messages[-1]["content"], flags=re.MULTILINE)
            return json.dumps({o: "An email." for o in ordinals})
        raise AssertionError(f"unscripted prompt: {system[:80]!r}")

    async def __call__(self, messages, **kwargs) -> ChatResult:
        self.calls.append(messages)
        return ChatResult(self.reply(messages), "openai", "fake-model", 100, 0, 10)


@pytest.fixture
def llm(settings, monkeypatch) -> ScriptedLLM:
    fake = ScriptedLLM()
    monkeypatch.setattr(llm_client, "chat_completion", fake)
    monkeypatch.setattr(embeddings, "_embed_voyage", lambda texts, _t: [_bow_vector(t) for t in texts])
    return fake


@pytest.fixture
async def api(llm):
    from llm_lawyer.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c
    await get_engine().dispose()


@pytest.fixture
async def case_id(api):
    cid = (await api.post("/cases", json={"name": f"relevance {uuid.uuid4().hex[:6]}"})).json()["id"]
    yield cid
    async with new_session() as s:
        await s.delete(await s.get(Case, uuid.UUID(cid)))
        await s.commit()


async def _actions(case_id: str) -> list[str]:
    async with new_session() as s:
        rows = await s.execute(
            select(AuditEvent.action)
            .where(AuditEvent.case_id == uuid.UUID(case_id))
            .order_by(AuditEvent.created_at)
        )
        return list(rows.scalars())


# --------------------------------------------------------------------------
# Rubric
# --------------------------------------------------------------------------
async def test_rubric_draft_needs_a_memo(api, case_id):
    r = await api.post(f"/cases/{case_id}/rubric/draft")
    assert r.status_code == 422
    assert (await api.post(f"/cases/{uuid.uuid4()}/rubric/draft")).status_code == 404


async def test_rubric_draft_is_a_proposal_until_saved(api, llm, case_id):
    await api.post(f"/cases/{case_id}/memories",
                   json={"kind": "key_legal_issues", "content": "Insider fraud; $25.1M diverted"})
    llm.reply = lambda m: json.dumps({"issues": [{"title": "Diversion"}], "date_from": "1995-10-15"})

    draft = await api.post(f"/cases/{case_id}/rubric/draft")
    assert draft.status_code == 200, draft.text
    body = draft.json()
    assert body["id"] is None and body["version"] is None
    assert body["rubric"]["issues"][0] == {"id": "I1", "title": "Diversion",
                                            "description": "", "key_terms": []}
    assert "Insider fraud" in llm.calls[-1][0]["content"]  # memo reached the prompt
    assert (await api.get(f"/cases/{case_id}/rubric")).status_code == 404  # nothing saved

    llm.reply = lambda m: "I can't help with that."
    assert (await api.post(f"/cases/{case_id}/rubric/draft")).status_code == 502


async def test_saving_creates_versions_and_audits_each(api, case_id):
    v1 = await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    assert v1.status_code == 200, v1.text
    assert v1.json()["version"] == 1 and v1.json()["created_at"]

    edited = {**RUBRIC, "issues": RUBRIC["issues"][:1]}
    v2 = await api.put(f"/cases/{case_id}/rubric", json=edited)
    assert v2.json()["version"] == 2

    current = (await api.get(f"/cases/{case_id}/rubric")).json()
    assert current["version"] == 2 and [i["id"] for i in current["rubric"]["issues"]] == ["I1"]
    assert (await _actions(case_id)).count("rubric_saved") == 2


async def test_invalid_rubric_is_rejected(api, case_id):
    dup = {**RUBRIC, "issues": [RUBRIC["issues"][0], RUBRIC["issues"][0]]}
    assert (await api.put(f"/cases/{case_id}/rubric", json=dup)).status_code == 422
    inverted = {**RUBRIC, "date_from": "1995-10-25", "date_to": "1995-10-15"}
    assert (await api.put(f"/cases/{case_id}/rubric", json=inverted)).status_code == 422
    assert (await api.put(f"/cases/{uuid.uuid4()}/rubric", json=RUBRIC)).status_code == 404


# --------------------------------------------------------------------------
# Review
# --------------------------------------------------------------------------
TRANSFER = "Move the Da Vinci proceeds through the Gibson account before Friday."
VACATION = "Margo, the Hawaii villa is booked for the 20th. Bring sunscreen!"
AMBIGUOUS = "Re: the package. Same place as last time."


def review_by_content(messages: list[dict]) -> str:
    """A reviewer that decides on what the document says."""
    user = messages[-1]["content"]
    if "Da Vinci" in user:
        return json.dumps({
            "label": "relevant", "issues": ["I1"], "confidence": 0.92,
            "evidence": [{"quote": "Move the Da Vinci proceeds through the Gibson account",
                          "issue": "I1"}],
            "reasoning": "Plans moving the diverted funds."})
    if "Hawaii" in user:
        return json.dumps({"label": "irrelevant", "issues": [], "evidence": [],
                           "reasoning": "Personal vacation plans.", "confidence": 0.95})
    return json.dumps({"label": "uncertain", "issues": ["I1"], "evidence": [],
                       "reasoning": "Unexplained 'package'.", "confidence": 0.4})


async def _doc(case_id: str, title: str, *chunks: str, production_type: str = "own",
               sha256: str | None = None, email_id: str | None = None,
               source_type: str = "email") -> str:
    async with new_session() as s:
        doc = Document(case_id=uuid.UUID(case_id), title=title, source_type=source_type,
                       storage_path=f"email/{uuid.uuid4()}", production_type=production_type,
                       sha256=sha256, email_id=uuid.UUID(email_id) if email_id else None)
        s.add(doc)
        await s.flush()
        for i, text in enumerate(chunks):
            s.add(Chunk(document_id=doc.id, ordinal=i, page=0, text=text, token_count=20))
        await s.commit()
        return str(doc.id)


async def _review(api, case_id: str, **params) -> list[dict]:
    async with api.stream("POST", f"/cases/{case_id}/relevancy/stream", params=params) as r:
        assert r.status_code == 200, await r.aread()
        return [json.loads(line) async for line in r.aiter_lines() if line]


def _docs(events: list[dict]) -> dict[str, dict]:
    return {e["title"]: e for e in events if e["type"] == "doc"}


async def _listed(api, case_id: str) -> dict[str, dict]:
    return {d["title"]: d for d in (await api.get(f"/cases/{case_id}/documents")).json()}


async def test_review_needs_a_saved_rubric(api, case_id):
    r = await api.post(f"/cases/{case_id}/relevancy/stream")
    assert r.status_code == 409 and "rubric" in r.text
    assert (await api.post(f"/cases/{uuid.uuid4()}/relevancy/stream")).status_code == 404


async def test_every_own_document_is_decided_on_its_content(api, llm, case_id):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    await _doc(case_id, "transfer", TRANSFER)
    await _doc(case_id, "vacation", VACATION)
    await _doc(case_id, "package", AMBIGUOUS)
    await _doc(case_id, "doj", TRANSFER, production_type="opposing")
    llm.reply = review_by_content

    events = await _review(api, case_id)
    assert events[0] == {"type": "started", "total": 3, "skipped": 0, "duplicates": 0,
                         "rubric_version": 1}
    assert events[-1] == {"type": "done", "total": 3, "relevant": 1, "irrelevant": 1,
                          "uncertain": 1}
    docs = _docs(events)
    assert set(docs) == {"transfer", "vacation", "package"}  # opposing side not reviewed
    assert docs["transfer"]["issues"] == ["I1"]
    assert docs["transfer"]["evidence"] == [
        {"quote": "Move the Da Vinci proceeds through the Gibson account", "issue": "I1"}]

    # One system prompt for the whole run (prompt-cache friendly), carrying the rubric.
    systems = {m[0]["content"] for m in llm.calls}
    assert len(systems) == 1 and "[I1] Diversion of funds" in systems.pop()

    listed = await _listed(api, case_id)
    assert listed["transfer"]["relevancy_label"] == "relevant"
    assert listed["transfer"]["relevancy_score"] == 0.92
    assert listed["transfer"]["relevancy_source"] == "ai"
    assert listed["transfer"]["relevancy_stale"] is False
    assert listed["vacation"]["relevancy_label"] == "irrelevant"
    assert listed["vacation"]["relevancy_evidence"] == []
    assert listed["doj"]["relevancy_label"] is None
    assert (await _actions(case_id)).count("relevancy_classified") == 3


async def test_reruns_review_only_what_is_pending(api, llm, case_id):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    await _doc(case_id, "transfer", TRANSFER)
    llm.reply = review_by_content
    await _review(api, case_id)

    again = await _review(api, case_id)
    assert again[0]["total"] == 0 and again[0]["skipped"] == 1

    # A new rubric version makes earlier AI decisions stale.
    await api.put(f"/cases/{case_id}/rubric", json={**RUBRIC, "key_terms": ["Gibson", "Plague"]})
    assert (await _listed(api, case_id))["transfer"]["relevancy_stale"] is True
    after_edit = await _review(api, case_id)
    assert after_edit[0]["total"] == 1 and after_edit[0]["rubric_version"] == 2

    everything = await _review(api, case_id, mode="all")
    assert everything[0]["total"] == 1


async def test_invented_evidence_is_not_trusted(api, llm, case_id):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    await _doc(case_id, "vacation", VACATION)
    llm.reply = lambda m: json.dumps({
        "label": "relevant", "issues": ["I1"],
        "evidence": [{"quote": "wire the $25.1M to Zurich", "issue": "I1"}]})

    [doc] = _docs(await _review(api, case_id)).values()
    assert doc["label"] == "uncertain" and doc["evidence"] == []
    async with new_session() as s:
        meta = (await s.execute(
            select(AuditEvent.event_metadata).where(AuditEvent.action == "relevancy_classified",
                                                   AuditEvent.case_id == uuid.UUID(case_id))
        )).scalar_one()
    assert meta["rejected_quotes"] == 1 and meta["rubric_version"] == 1


async def test_a_failed_review_records_nothing_and_is_retried(api, llm, case_id):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    await _doc(case_id, "transfer", TRANSFER)

    def down(messages):
        raise RuntimeError("all providers down")

    llm.reply = down
    events = await _review(api, case_id)
    assert _docs(events)["transfer"]["error"].startswith("LLM unavailable")
    assert events[-1]["failed"] == 1
    assert (await _listed(api, case_id))["transfer"]["relevancy_label"] is None

    llm.reply = review_by_content
    assert _docs(await _review(api, case_id))["transfer"]["label"] == "relevant"


async def test_long_documents_are_read_in_full(api, llm, case_id, monkeypatch):
    monkeypatch.setenv("RELEVANCE_WINDOW_TOKENS", "30")
    from llm_lawyer.config import get_settings

    get_settings.cache_clear()
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    # The relevant passage is on the last of three chunks (20 tokens each).
    await _doc(case_id, "report", "Quarterly numbers.", "Office move.", TRANSFER)
    llm.reply = lambda m: (review_by_content(m) if "Da Vinci" in m[-1]["content"]
                           else json.dumps({"label": "irrelevant"}))

    [doc] = _docs(await _review(api, case_id)).values()
    assert doc["label"] == "relevant" and doc["parts"] == 3
    assert len(llm.calls) == 3


async def test_lawyer_decisions_are_never_overwritten(api, llm, case_id):
    from llm_lawyer.api.routes import relevancy
    from llm_lawyer.pipelines.relevance import Decision

    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    decided = await _doc(case_id, "decided", TRANSFER)
    async with new_session() as s:
        doc = await s.get(Document, uuid.UUID(decided))
        doc.relevancy_label, doc.relevancy_source = "irrelevant", "lawyer"
        await s.commit()

    llm.reply = review_by_content
    events = await _review(api, case_id, mode="all")
    assert events[0]["total"] == 0 and events[0]["skipped"] == 1

    # And if the lawyer decides while a run is in flight, the run backs off.
    from llm_lawyer.pipelines.rubric import Rubric

    run = relevancy._Run(uuid.UUID(case_id), uuid.uuid4(), 1, Rubric.model_validate(RUBRIC), "S")
    async with new_session() as s:
        saved = await relevancy._save(s, run, uuid.UUID(decided), Decision("relevant"), 1)
    assert saved is False
    assert (await _listed(api, case_id))["decided"]["relevancy_label"] == "irrelevant"


# --------------------------------------------------------------------------
# Search signals: queue order and hints
# --------------------------------------------------------------------------
async def _email(api, case_id: str, **fields) -> None:
    r = await api.post(f"/cases/{case_id}/emails", json=fields)
    assert r.status_code == 200, r.text


async def test_signals_order_the_queue_and_hint_the_reviewer(api, llm, case_id, monkeypatch):
    monkeypatch.setenv("LLM_MAX_CONCURRENCY", "1")  # reviews start in queue order
    from llm_lawyer.config import get_settings

    get_settings.cache_clear()
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    # Uploaded first, so it would be reviewed first without signals.
    await _email(api, case_id, from_addr="pro@golfclub.example", subject="Tee times",
                 body="Saturday tee times are open at the club.",
                 timestamp="1996-03-02T10:00:00Z")
    await _email(api, case_id, from_addr="Eugene Belford <ebelford@ellingson.com>",
                 to_addrs="mwallace@ellingson.com", subject="Friday",
                 body=TRANSFER, timestamp="1995-10-20T09:30:00Z")

    contextualizer = llm.reply

    def reply(messages):
        if "first-pass document reviewer" in messages[0]["content"]:
            return review_by_content(messages)
        return contextualizer(messages)

    llm.reply = reply
    await _review(api, case_id)

    reviews = [m[-1]["content"] for m in llm.calls if "first-pass" in m[0]["content"]]
    assert "Da Vinci" in reviews[0] and "tee times" in reviews[1]
    assert (
        "<search_hints>\n"
        "Case terms found by search: Gibson, Da Vinci\n"
        "Key people in the header: Eugene Belford (sender)\n"
        "Sent 1995-10-20, inside the key date range\n"
        "</search_hints>"
    ) in reviews[0]
    assert "Sent 1996-03-02, outside the key date range" in reviews[1]

    listed = {d["title"].split(" · ")[0]: d for d in (await api.get(f"/cases/{case_id}/documents")).json()}
    hot, cold = listed["Friday"]["relevancy_signals"], listed["Tee times"]["relevancy_signals"]
    assert hot["terms"] == ["Gibson", "Da Vinci"] and hot["in_date_range"] is True
    assert set(hot["issue_similarity"]) == {"I1", "I2"}
    assert hot["issue_similarity"]["I1"] > cold["issue_similarity"]["I1"]
    assert hot["priority"] > cold["priority"]


async def test_review_goes_ahead_without_embeddings(api, llm, case_id, monkeypatch):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    await _doc(case_id, "transfer", TRANSFER)
    async with new_session() as s:  # give the chunk a vector so similarity is attempted
        await s.execute(Chunk.__table__.update().values(
            embedding=_bow_vector(TRANSFER), embedding_model="voyage-law-2"))
        await s.commit()

    def down(texts, input_type):
        raise RuntimeError("voyage down")

    monkeypatch.setattr(embeddings, "_embed_voyage", down)
    llm.reply = review_by_content
    [doc] = _docs(await _review(api, case_id)).values()
    assert doc["label"] == "relevant" and doc["signals"]["issue_similarity"] == {}


# --------------------------------------------------------------------------
# Exact duplicates and email families
# --------------------------------------------------------------------------
def _reviews(llm) -> list[str]:
    return [m[-1]["content"] for m in llm.calls if "first-pass" in m[0]["content"]]


async def test_exact_duplicates_are_read_once(api, llm, case_id):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    first = await _doc(case_id, "belford copy", TRANSFER, sha256="a" * 64)
    await _doc(case_id, "wallace copy", TRANSFER, sha256="a" * 64)
    await _doc(case_id, "vacation", VACATION, sha256="b" * 64)
    llm.reply = review_by_content

    events = await _review(api, case_id)
    assert events[0]["duplicates"] == 1
    assert len(_reviews(llm)) == 2  # the second copy is never read
    docs = _docs(events)
    assert docs["wallace copy"]["label"] == "relevant"
    assert docs["wallace copy"]["duplicate_of"] == first
    assert docs["wallace copy"]["evidence"] == docs["belford copy"]["evidence"]
    assert events[-1]["duplicates"] == 1 and events[-1]["relevant"] == 2

    listed = await _listed(api, case_id)
    assert listed["wallace copy"]["relevancy_source"] == "duplicate"
    assert listed["wallace copy"]["relevancy_basis_id"] == first


async def test_a_new_copy_inherits_an_existing_decision_without_review(api, llm, case_id):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    lawyer = await _doc(case_id, "original", TRANSFER, sha256="c" * 64)
    async with new_session() as s:  # a lawyer has decided the original
        doc = await s.get(Document, uuid.UUID(lawyer))
        doc.relevancy_label, doc.relevancy_source = "irrelevant", "lawyer"
        doc.relevancy_reasoning = "Reviewed: personal matter."
        await s.commit()
    await _doc(case_id, "later copy", TRANSFER, sha256="c" * 64)
    llm.reply = review_by_content

    events = await _review(api, case_id)
    assert _reviews(llm) == []
    copy = _docs(events)["later copy"]
    assert copy["label"] == "irrelevant" and copy["duplicate_of"] == lawyer
    assert copy["reasoning"] == "Reviewed: personal matter."


async def test_copies_of_a_failed_review_stay_undecided(api, llm, case_id):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    await _doc(case_id, "one", TRANSFER, sha256="d" * 64)
    await _doc(case_id, "two", TRANSFER, sha256="d" * 64)

    def down(messages):
        raise RuntimeError("all providers down")

    llm.reply = down
    events = await _review(api, case_id)
    assert {e["title"]: bool(e.get("error")) for e in events if e["type"] == "doc"} == {
        "one": True, "two": True}
    assert events[-1]["failed"] == 2
    assert all(d["relevancy_label"] is None for d in (await _listed(api, case_id)).values())


async def test_attachments_join_their_email_family(api, llm, case_id):
    """Uploading with email_id makes a family; a relevant member makes the
    whole family go to production, and it follows later decision changes."""
    email = (await api.post(f"/cases/{case_id}/emails", json={
        "from_addr": "ebelford@ellingson.com", "subject": "See attached",
        "body": TRANSFER})).json()
    other_case = (await api.post("/cases", json={"name": "other"})).json()["id"]
    try:
        bad = await api.post("/documents", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
                             data={"case_id": other_case, "email_id": email["id"]})
        assert bad.status_code == 422
        side = await api.post("/documents", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
                              data={"case_id": case_id, "email_id": email["id"],
                                    "production_type": "opposing"})
        assert side.status_code == 422
    finally:
        async with new_session() as s:
            await s.delete(await s.get(Case, uuid.UUID(other_case)))
            await s.commit()

    attachment = await _doc(case_id, "budget.xlsx", "Q3 budget table.",
                            email_id=email["id"], source_type="pdf")
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    contextualizer = llm.reply
    llm.reply = lambda m: (
        review_by_content(m) if "Da Vinci" in m[-1]["content"]
        else json.dumps({"label": "irrelevant", "reasoning": "A budget table."})
        if "first-pass" in m[0]["content"] else contextualizer(m)
    )
    await _review(api, case_id)

    listed = await _listed(api, case_id)
    att = listed["budget.xlsx"]
    assert att["relevancy_label"] == "irrelevant"  # its own decision is kept…
    assert att["relevancy_family_relevant"] is True  # …but it goes out with its family
    parent = next(d for t, d in listed.items() if t.startswith("See attached"))
    assert parent["relevancy_family_relevant"] is False  # relevant on its own

    emails = (await api.get(f"/cases/{case_id}/emails")).json()
    assert [a["id"] for a in emails[0]["attachments"]] == [attachment]  # body isn't an attachment

    async with new_session() as s:  # the parent is overturned: the family no longer goes out
        doc = await s.get(Document, uuid.UUID(parent["id"]))
        doc.relevancy_label, doc.relevancy_source = "irrelevant", "lawyer"
        await s.commit()
    assert (await _listed(api, case_id))["budget.xlsx"]["relevancy_family_relevant"] is False


# --------------------------------------------------------------------------
# Lawyer decisions, samples and metrics
# --------------------------------------------------------------------------
async def _ai_reviewed(api, llm, case_id: str, docs: dict[str, str]) -> dict[str, str]:
    """Create documents and run the AI review; returns title -> id."""
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    ids = {title: await _doc(case_id, title, text) for title, text in docs.items()}
    llm.reply = review_by_content
    await _review(api, case_id)
    return ids


async def test_lawyer_decision_keeps_what_the_ai_said(api, llm, case_id):
    ids = await _ai_reviewed(api, llm, case_id, {"vacation": VACATION})
    r = await api.patch(f"/documents/{ids['vacation']}/relevancy",
                        json={"label": "relevant", "issues": ["I1"],
                              "reason": "The villa was paid from the diverted funds."})
    assert r.status_code == 200, r.text
    assert r.json()["ai_label"] == "irrelevant" and r.json()["issues"] == ["I1"]

    doc = (await _listed(api, case_id))["vacation"]
    assert (doc["relevancy_label"], doc["relevancy_source"]) == ("relevant", "lawyer")
    assert doc["relevancy_reasoning"] == "The villa was paid from the diverted funds."
    assert "relevancy_decided" in await _actions(case_id)

    # The AI never re-reviews it…
    assert (await _review(api, case_id, mode="all"))[0]["total"] == 0
    # …and the correction becomes a precedent in the reviewer's prompt.
    await _doc(case_id, "new", TRANSFER)
    await _review(api, case_id)
    system = llm.calls[-1][0]["content"]
    assert ("- Reviewer said not relevant; lawyer decided relevant. "
            "Lawyer's reason: The villa was paid from the diverted funds.") in system
    assert "vacation" not in system  # titles are untrusted; never in the system prompt


async def test_confirming_the_ai_keeps_its_quotes(api, llm, case_id):
    ids = await _ai_reviewed(api, llm, case_id, {"transfer": TRANSFER})
    r = await api.patch(f"/documents/{ids['transfer']}/relevancy", json={"label": "relevant"})
    assert r.json()["issues"] == ["I1"]
    doc = (await _listed(api, case_id))["transfer"]
    assert doc["relevancy_evidence"] and doc["relevancy_reasoning"] == "Plans moving the diverted funds."


async def test_lawyer_decision_validation(api, llm, case_id):
    ids = await _ai_reviewed(api, llm, case_id, {"transfer": TRANSFER})
    doj = await _doc(case_id, "doj", TRANSFER, production_type="opposing")
    url = f"/documents/{ids['transfer']}/relevancy"
    assert (await api.patch(url, json={"label": "relevant", "issues": ["I9"]})).status_code == 422
    assert (await api.patch(url, json={"label": "irrelevant", "issues": ["I1"]})).status_code == 422
    assert (await api.patch(url, json={"label": "uncertain"})).status_code == 422
    assert (await api.patch(f"/documents/{doj}/relevancy", json={"label": "relevant"})).status_code == 409
    assert (await api.patch(f"/documents/{uuid.uuid4()}/relevancy",
                            json={"label": "relevant"})).status_code == 404


async def test_lawyer_decision_carries_to_exact_duplicates(api, llm, case_id):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    one = await _doc(case_id, "one", VACATION, sha256="e" * 64)
    two = await _doc(case_id, "two", VACATION, sha256="e" * 64)
    llm.reply = review_by_content
    await _review(api, case_id)

    r = await api.patch(f"/documents/{one}/relevancy", json={"label": "relevant"})
    assert r.json()["duplicates_updated"] == [two]
    listed = await _listed(api, case_id)
    assert listed["two"]["relevancy_label"] == "relevant"
    assert (listed["two"]["relevancy_source"], listed["two"]["relevancy_basis_id"]) == ("duplicate", one)


async def test_samples_and_metrics(api, llm, case_id):
    docs = {f"transfer {i}": f"{TRANSFER} #{i}" for i in range(4)}
    docs |= {f"vacation {i}": f"{VACATION} #{i}" for i in range(6)}
    docs["package"] = AMBIGUOUS
    ids = await _ai_reviewed(api, llm, case_id, docs)

    empty = (await api.get(f"/cases/{case_id}/relevancy/metrics")).json()
    assert empty["counts"] == {"ai_relevant": 4, "ai_uncertain": 1, "ai_irrelevant": 6,
                               "needs_lawyer": 1, "awaiting_ai": 0, "lawyer_decided": 0}
    assert empty["recall"] is None and "sample" in empty["recall_note"]

    # A reproducible draw from the not-relevant pile.
    draw = lambda **kw: api.post(f"/cases/{case_id}/relevancy/samples", json=kw)  # noqa: E731
    a = (await draw(stratum="irrelevant", size=4, seed=7)).json()
    b = (await draw(stratum="irrelevant", size=4, seed=7)).json()
    assert [d["id"] for d in a["documents"]] == [d["id"] for d in b["documents"]]
    assert a["population"] == 6 and len(a["documents"]) == 4
    assert all(d["ai_label"] == "irrelevant" for d in a["documents"])
    assert len((await draw(stratum="relevant", size=50)).json()["documents"]) == 4  # capped

    # The lawyer checks both samples: one miss in the not-relevant pile,
    # one false positive in the relevant pile; and resolves the uncertain doc.
    rel_sample = (await api.get(f"/cases/{case_id}/relevancy/metrics")).json()["samples"][0]
    irr_ids = [d["id"] for d in b["documents"]]
    for i, doc_id in enumerate(irr_ids):
        await api.patch(f"/documents/{doc_id}/relevancy",
                        json={"label": "relevant" if i == 0 else "irrelevant"})
    for i, d in enumerate(rel_sample["documents"]):
        await api.patch(f"/documents/{d['id']}/relevancy",
                        json={"label": "irrelevant" if i == 0 else "relevant"})

    # Recall is withheld while the needs-review document is undecided: it
    # isn't produced, and nobody knows yet whether it is relevant.
    waiting = (await api.get(f"/cases/{case_id}/relevancy/metrics")).json()
    assert waiting["recall"] is None and "await" in waiting["recall_note"]
    assert waiting["precision"]["n"] == 4

    await api.patch(f"/documents/{ids['package']}/relevancy", json={"label": "relevant"})

    m = (await api.get(f"/cases/{case_id}/relevancy/metrics")).json()
    assert (m["precision"]["k"], m["precision"]["n"]) == (3, 4)
    assert (m["elusion"]["k"], m["elusion"]["n"]) == (1, 4)
    # found = 0.75 * 4 + 1 (from needs-review) = 4; missed = 0.25 * 6 = 1.5
    assert m["recall"]["value"] == pytest.approx(4 / 5.5)
    assert m["recall"]["low"] < m["recall"]["value"] < m["recall"]["high"]
    assert m["agreement"]["decided"] == 9 and m["agreement"]["agreed"] == 6
    assert {"ai": "uncertain", "lawyer": "relevant", "count": 1} in m["agreement"]["matrix"]
    assert m["counts"]["ai_relevant"] == 4  # the AI's piles don't move when a lawyer decides


async def test_sampling_an_empty_pile_is_a_conflict(api, case_id):
    r = await api.post(f"/cases/{case_id}/relevancy/samples", json={"stratum": "relevant"})
    assert r.status_code == 409


# --------------------------------------------------------------------------
# Relevance gates redaction
# --------------------------------------------------------------------------
SSN_TEXT = "Wire details for Friday. SSN on file: 412-67-3901."


def redact_ssn(messages: list[dict]) -> str:
    if "Identify spans" not in messages[0]["content"]:
        raise AssertionError("expected a redaction prompt")
    ordinals = re.findall(r"\[chunk_ordinal=(\d+)", messages[-1]["content"])
    if "412-67-3901" not in messages[-1]["content"]:
        return "[]"
    return json.dumps([{"chunk_ordinal": int(ordinals[0]), "span": "SSN on file: 412-67-3901",
                        "label": "PII", "confidence": 0.97, "reasoning": "SSN."}])


async def _set_label(doc_id: str, label: str | None, source: str = "ai") -> None:
    async with new_session() as s:
        doc = await s.get(Document, uuid.UUID(doc_id))
        doc.relevancy_label, doc.relevancy_source = label, source
        await s.commit()


@pytest.mark.parametrize(
    ("label", "message"),
    [(None, "for relevance first"), ("uncertain", "A lawyer must decide"),
     ("irrelevant", "not produced")],
)
async def test_only_produced_documents_are_redacted(api, llm, case_id, label, message):
    doc = await _doc(case_id, "memo", SSN_TEXT)
    await _set_label(doc, label)
    llm.reply = redact_ssn

    r = await api.post(f"/documents/{doc}/redactions/run")
    assert r.status_code == 409 and message in r.json()["detail"]
    shown = (await api.get(f"/documents/{doc}")).json()
    assert shown["in_production"] is False and message in shown["production_note"]
    assert llm.calls == []

    await _set_label(doc, "relevant", source="lawyer")
    assert (await api.post(f"/documents/{doc}/redactions/run")).json()["created"] == 1
    assert (await api.get(f"/documents/{doc}")).json()["in_production"] is True


async def test_family_members_of_a_relevant_document_are_redacted(api, llm, case_id):
    email = (await api.post(f"/cases/{case_id}/emails", json={"subject": "Wire", "body": "x"})).json()
    async with new_session() as s:
        parent_id = (await s.execute(
            select(Document.id).where(Document.email_id == uuid.UUID(email["id"]))
        )).scalar_one()
    attachment = await _doc(case_id, "form.pdf", SSN_TEXT, email_id=email["id"], source_type="pdf")
    await _set_label(attachment, "irrelevant")
    llm.reply = redact_ssn
    assert (await api.post(f"/documents/{attachment}/redactions/run")).status_code == 409

    await _set_label(str(parent_id), "relevant")
    run = await api.post(f"/documents/{attachment}/redactions/run")
    assert run.status_code == 200 and run.json()["created"] == 1


async def test_case_redaction_run_covers_the_production(api, llm, case_id):
    relevant = [await _doc(case_id, f"relevant {i}", SSN_TEXT) for i in range(2)]
    for d in relevant:
        await _set_label(d, "relevant")
    await _set_label(await _doc(case_id, "vacation", VACATION), "irrelevant")
    await _doc(case_id, "unreviewed", SSN_TEXT)
    llm.reply = redact_ssn

    async with api.stream("POST", f"/cases/{case_id}/redactions/stream") as r:
        events = [json.loads(line) async for line in r.aiter_lines() if line]
    assert events[0] == {"type": "started", "documents": 2, "not_in_production": 2}
    assert [e["title"] for e in events if e["type"] == "document"] == ["relevant 0", "relevant 1"]
    assert {e["document_id"] for e in events if e["type"] == "redaction"} == set(relevant)
    assert events[-1] == {"type": "done", "documents": 2, "total": 2}

    # Already-redacted documents are skipped unless asked to redo them.
    async with api.stream("POST", f"/cases/{case_id}/redactions/stream") as r:
        again = [json.loads(line) async for line in r.aiter_lines() if line]
    assert again[0]["documents"] == 0
    assert (await api.post(f"/cases/{uuid.uuid4()}/redactions/stream")).status_code == 404



async def test_samples_from_an_older_rubric_are_not_used(api, llm, case_id):
    docs = {f"vacation {i}": f"{VACATION} #{i}" for i in range(3)}
    await _ai_reviewed(api, llm, case_id, docs)
    sample = (await api.post(f"/cases/{case_id}/relevancy/samples",
                             json={"stratum": "irrelevant", "size": 3})).json()
    assert sample["stale"] is False and all(d["in_pile"] for d in sample["documents"])
    for d in sample["documents"]:
        await api.patch(f"/documents/{d['id']}/relevancy", json={"label": "irrelevant"})
    assert (await api.get(f"/cases/{case_id}/relevancy/metrics")).json()["elusion"]["n"] == 3

    await api.put(f"/cases/{case_id}/rubric", json={**RUBRIC, "key_terms": ["Plague"]})
    m = (await api.get(f"/cases/{case_id}/relevancy/metrics")).json()
    assert m["samples"][0]["stale"] is True and m["elusion"] is None
    assert m["counts"]["ai_irrelevant"] == 0  # no pile exists yet under v2


async def test_a_relabelled_document_leaves_its_sample(api, llm, case_id):
    ids = await _ai_reviewed(api, llm, case_id, {"vacation": VACATION})
    sample = (await api.post(f"/cases/{case_id}/relevancy/samples",
                             json={"stratum": "irrelevant"})).json()
    await api.patch(f"/documents/{ids['vacation']}/relevancy", json={"label": "relevant"})
    async with new_session() as s:  # a later AI pass had relabelled it
        doc = await s.get(Document, uuid.UUID(ids["vacation"]))
        doc.relevancy_ai_label = "uncertain"
        await s.commit()
    m = (await api.get(f"/cases/{case_id}/relevancy/metrics")).json()
    [d] = m["samples"][0]["documents"]
    assert d["id"] == sample["documents"][0]["id"] and d["in_pile"] is False
    assert m["elusion"]["n"] == 0


async def test_a_lawyer_decision_shows_no_ai_confidence(api, llm, case_id):
    ids = await _ai_reviewed(api, llm, case_id, {"vacation": VACATION})
    assert (await _listed(api, case_id))["vacation"]["relevancy_score"] == 0.95
    await api.patch(f"/documents/{ids['vacation']}/relevancy", json={"label": "relevant"})
    assert (await _listed(api, case_id))["vacation"]["relevancy_score"] is None


async def test_issue_ids_are_never_reused(api, llm, case_id):
    v1 = (await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)).json()
    assert v1["used_issue_ids"] == ["I1", "I2"]
    v2 = (await api.put(f"/cases/{case_id}/rubric",
                        json={**RUBRIC, "issues": RUBRIC["issues"][:1]})).json()
    assert v2["used_issue_ids"] == ["I1", "I2"]  # I2 is retired, not free

    await api.post(f"/cases/{case_id}/memories",
                   json={"kind": "key_legal_issues", "content": "Fraud"})
    llm.reply = lambda m: json.dumps({"issues": [{"title": "A"}, {"title": "B"}]})
    draft = (await api.post(f"/cases/{case_id}/rubric/draft")).json()
    assert [i["id"] for i in draft["rubric"]["issues"]] == ["I3", "I4"]


async def test_signals_survive_an_openai_embedding_failure(api, llm, case_id, monkeypatch):
    await api.put(f"/cases/{case_id}/rubric", json=RUBRIC)
    await _doc(case_id, "transfer", TRANSFER)
    async with new_session() as s:
        await s.execute(Chunk.__table__.update().values(
            embedding=_bow_vector(TRANSFER), embedding_model="text-embedding-3-small"))
        await s.commit()

    def rate_limited(texts):
        raise RuntimeError("429 from the embeddings API")

    monkeypatch.setattr(embeddings, "_embed_openai", rate_limited)
    llm.reply = review_by_content
    events = await _review(api, case_id)
    assert _docs(events)["transfer"]["label"] == "relevant" and events[-1]["type"] == "done"


async def test_documents_no_longer_produced_leave_the_privilege_log_and_rehearsal(api, llm, case_id):
    doc = await _doc(case_id, "memo", SSN_TEXT)
    await _set_label(doc, "relevant")
    llm.reply = redact_ssn
    await api.post(f"/documents/{doc}/redactions/run")
    [red] = (await api.get(f"/documents/{doc}/redactions")).json()
    await api.patch(f"/redactions/{red['id']}", json={"status": "accepted"})

    from llm_lawyer.api.routes.consolidated import _build_aggregate

    async with new_session() as s:
        assert len((await _build_aggregate(s, uuid.UUID(case_id)))["privilege_log"]) == 1
    await _set_label(doc, "irrelevant", source="lawyer")  # later found not relevant
    async with new_session() as s:
        assert (await _build_aggregate(s, uuid.UUID(case_id)))["privilege_log"] == []
    llm.calls.clear()
    async with api.stream("POST", f"/cases/{case_id}/qa/run") as r:
        events = [json.loads(line) async for line in r.aiter_lines() if line]
    assert not [e for e in events if e["type"] == "challenge"]
    assert llm.calls == []
