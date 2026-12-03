"""Map step of map-reduce summarisation."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass

import pytest

from llm_lawyer.llm.client import ChatResult
from llm_lawyer.pipelines import summarise
from llm_lawyer.pipelines.summarise import (
    SummarisationError,
    pack_batches,
    parse_summaries,
    summarise_chunks,
)


@dataclass
class C:
    ordinal: int
    text: str
    token_count: int | None = 100


def _ordinals_in(prompt: str) -> list[int]:
    return [int(n) for n in re.findall(r"^\[(\d+)\]", prompt, flags=re.MULTILINE)]


def _result(payload: dict) -> ChatResult:
    return ChatResult(json.dumps(payload), "openai", "m", 0, 0, 0)


def test_pack_batches_respects_budget_and_order():
    chunks = [C(i, f"t{i}", 400) for i in range(5)]
    batches = pack_batches(chunks, max_tokens=1000)
    assert [[c.ordinal for c in b] for b in batches] == [[0, 1], [2, 3], [4]]


def test_oversized_chunk_gets_its_own_batch():
    batches = pack_batches([C(0, "a", 50), C(1, "b", 5000), C(2, "c", 50)], max_tokens=1000)
    assert [[c.ordinal for c in b] for b in batches] == [[0], [1], [2]]


def test_parse_summaries_keys_by_ordinal_and_ignores_strays():
    text = json.dumps({"3": " three ", "4": "four", "99": "not asked", "x": "junk", "5": ""})
    assert parse_summaries(text, {3, 4, 5}) == {3: "three", 4: "four"}


async def test_map_runs_batches_concurrently_and_aligns_by_ordinal(monkeypatch, settings):
    in_flight = peak = 0

    async def fake_chat(messages, **kwargs):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        ordinals = _ordinals_in(messages[-1]["content"])
        # Answer in REVERSE order: alignment must not depend on position.
        return _result({str(o): f"summary {o}" for o in reversed(ordinals)})

    monkeypatch.setattr(summarise.llm_client, "chat_completion", fake_chat)
    chunks = [C(i, f"text {i}", 500) for i in range(8)]
    out = await summarise_chunks(chunks, max_batch_tokens=1000, max_concurrency=3)

    assert out == {i: f"summary {i}" for i in range(8)}
    assert 1 < peak <= 3


async def test_missing_and_failed_batches_fall_back_to_excerpts(monkeypatch, settings):
    calls = 0

    async def fake_chat(messages, **kwargs):
        nonlocal calls
        calls += 1
        ordinals = _ordinals_in(messages[-1]["content"])
        if 0 in ordinals:
            raise RuntimeError("provider down")
        return _result({str(o): f"s{o}" for o in ordinals if o != 3})  # skips chunk 3

    monkeypatch.setattr(summarise.llm_client, "chat_completion", fake_chat)
    chunks = [C(i, f"original text {i}", 500) for i in range(4)]
    out = await summarise_chunks(chunks, max_batch_tokens=1000)

    assert out[0] == "original text 0" and out[1] == "original text 1"  # failed batch
    assert out[2] == "s2"
    assert out[3] == "original text 3"  # skipped by the model
    assert calls == 2


async def test_every_batch_failing_raises(monkeypatch, settings):
    async def down(messages, **kwargs):
        raise RuntimeError("all providers down")

    monkeypatch.setattr(summarise.llm_client, "chat_completion", down)
    with pytest.raises(SummarisationError):
        await summarise_chunks([C(0, "a"), C(1, "b")])
