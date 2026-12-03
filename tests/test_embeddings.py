"""Embedding provenance and the Voyage circuit breaker."""
from __future__ import annotations

import pytest

from llm_lawyer.rag import embeddings
from llm_lawyer.rag.embeddings import EmbeddingUnavailable, embed_documents, embed_query


@pytest.fixture
def providers(monkeypatch, settings):
    calls: list[str] = []
    state = {"voyage_up": True}

    def fake_voyage(texts, input_type):
        calls.append("voyage")
        if not state["voyage_up"]:
            raise ConnectionError("voyage down")
        return [[1.0, 0.0] for _ in texts]

    def fake_openai(texts):
        calls.append("openai")
        return [[0.0, 1.0] for _ in texts]

    monkeypatch.setattr(embeddings, "_embed_voyage", fake_voyage)
    monkeypatch.setattr(embeddings, "_embed_openai", fake_openai)
    return calls, state


async def test_vectors_are_tagged_with_the_model_that_made_them(providers, settings):
    res = await embed_documents(["a", "b"])
    assert res.model == settings.voyage_model
    assert len(res.vectors) == 2


async def test_fallback_is_tagged_as_the_fallback_model_and_trips_breaker(providers, settings):
    calls, state = providers
    state["voyage_up"] = False
    res = await embed_documents(["a"])
    assert res.model == settings.openai_embedding_model
    assert embeddings._voyage_on_cooldown()

    # While the breaker is open Voyage isn't even attempted.
    calls.clear()
    await embed_documents(["b"])
    assert calls == ["openai"]


async def test_pinned_query_never_crosses_models(providers, settings):
    calls, state = providers
    state["voyage_up"] = False
    with pytest.raises(EmbeddingUnavailable):
        await embed_query("q", model=settings.voyage_model)
    assert "openai" not in calls  # no silent cross-model fallback

    vec, model = await embed_query("q", model=settings.openai_embedding_model)
    assert model == settings.openai_embedding_model and vec == [0.0, 1.0]


async def test_unknown_model_is_rejected(providers):
    with pytest.raises(EmbeddingUnavailable):
        await embed_query("q", model="some-retired-model")
