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

from llm_lawyer.db.models import AuditEvent, Case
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
