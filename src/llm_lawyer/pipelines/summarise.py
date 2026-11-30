"""Map step of the map-reduce document summariser.

* **Map** — chunks are packed into token-bounded batches and each batch is
  summarised by its own LLM call, run concurrently under a semaphore
  (:attr:`Settings.llm_max_concurrency`). Long documents therefore never
  overflow a single context window, and wall-clock time is roughly one
  batch's latency rather than the sum of all of them.
* **Reduce** — the caller hands the per-chunk summaries (plus the Case Context
  Memo) to one synthesis call; see ``api/routes/analyses.py``.

Summaries are keyed by chunk ordinal, not list position: if the model skips or
reorders an item, a summary can never be attributed to the wrong chunk. Any
chunk the map step didn't cover falls back to a truncated excerpt of its own
text, so the reduce step still sees every part of the document.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Protocol

from llm_lawyer.config import get_settings
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.llm.structured import extract_json

logger = logging.getLogger(__name__)

DEFAULT_BATCH_TOKENS = 6000
FALLBACK_CHARS = 240


class SummarisableChunk(Protocol):
    ordinal: int
    text: str
    token_count: int | None


class SummarisationError(RuntimeError):
    """Every map batch failed — there is nothing to reduce."""


def _tokens(chunk: SummarisableChunk) -> int:
    return chunk.token_count or max(1, len(chunk.text) // 4)


def pack_batches(
    chunks: Sequence[SummarisableChunk], max_tokens: int = DEFAULT_BATCH_TOKENS
) -> list[list[SummarisableChunk]]:
    """Greedy in-order packing; a single oversized chunk gets its own batch."""
    batches: list[list[SummarisableChunk]] = []
    current: list[SummarisableChunk] = []
    used = 0
    for c in chunks:
        t = _tokens(c)
        if current and used + t > max_tokens:
            batches.append(current)
            current, used = [], 0
        current.append(c)
        used += t
    if current:
        batches.append(current)
    return batches


def parse_summaries(response_text: str, expected: set[int]) -> dict[int, str]:
    """Accept ``{"<ordinal>": "summary", ...}``; ignore ordinals not asked for."""
    data = extract_json(response_text)
    if not isinstance(data, dict):
        return {}
    out: dict[int, str] = {}
    for key, value in data.items():
        try:
            ordinal = int(key)
        except (TypeError, ValueError):
            continue
        if ordinal in expected and isinstance(value, str) and value.strip():
            out[ordinal] = value.strip()
    return out


def _fallback(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= FALLBACK_CHARS else flat[:FALLBACK_CHARS].rstrip() + "…"


async def _summarise_batch(
    batch: Sequence[SummarisableChunk], sem: asyncio.Semaphore
) -> dict[int, str] | None:
    excerpts = "\n\n".join(f"[{c.ordinal}] {c.text}" for c in batch)
    async with sem:
        try:
            result = await llm_client.chat_completion(
                [
                    {"role": "system", "content": PROMPTS.CHUNK_SUMMARISER_SYSTEM},
                    {
                        "role": "user",
                        "content": PROMPTS.render(
                            PROMPTS.CHUNK_SUMMARISER_USER, {"excerpts": excerpts}
                        ),
                    },
                ],
                task="structured",
                json_mode=True,
            )
        except Exception as e:  # noqa: BLE001 — one failed batch degrades, not aborts
            logger.warning("summary batch (%d chunks) failed: %s", len(batch), e)
            return None
    return parse_summaries(result.text, {c.ordinal for c in batch})


async def summarise_chunks(
    chunks: Sequence[SummarisableChunk],
    *,
    max_batch_tokens: int = DEFAULT_BATCH_TOKENS,
    max_concurrency: int | None = None,
) -> dict[int, str]:
    """Return ``{ordinal: one-sentence summary}`` for every chunk."""
    if not chunks:
        return {}
    concurrency = max_concurrency or get_settings().llm_max_concurrency
    sem = asyncio.Semaphore(max(1, concurrency))
    batches = pack_batches(chunks, max_batch_tokens)
    results = await asyncio.gather(*(_summarise_batch(b, sem) for b in batches))
    if all(r is None for r in results):
        raise SummarisationError(f"all {len(batches)} summary batches failed")

    summaries: dict[int, str] = {}
    for r in results:
        summaries.update(r or {})
    missing = [c for c in chunks if c.ordinal not in summaries]
    if missing:
        logger.info("map step left %d/%d chunks unsummarised; using excerpts",
                    len(missing), len(chunks))
    for c in missing:
        summaries[c.ordinal] = _fallback(c.text)
    return summaries
