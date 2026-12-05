"""Claude, through the official Anthropic SDK.

OpenAI, Gemini and Groq share the OpenAI Chat Completions protocol
(``llm/client.py``). Claude has its own Messages API, so it gets this adapter;
the fallback chain treats it like any other provider.

What differs from the OpenAI-protocol providers, and how it's handled:

* **System prompt.** A separate ``system`` field, not a message. It is sent
  with a cache breakpoint: our system prompts (case memo, rubric, rules) are
  identical across a run, so every call after the first reads them from the
  prompt cache at a fraction of the price.
* **No temperature.** Current Claude models sample with their defaults only.
  How hard the model thinks is set with ``effort`` instead.
* **Thinking.** Current models think adaptively by default; ``max_tokens``
  covers thinking as well as the answer, so it is set higher than for the
  other providers. Only the text blocks are returned.
* **JSON.** There is no ``json_object`` mode to switch on; our prompts ask
  for JSON and every caller parses it defensively (``extract_json``).
* **Refusals.** Server-side fallback is on, so if a safety classifier
  declines a request, Anthropic retries it on a fallback model in the same
  call. If the reply still ends in a refusal, or is cut off at
  ``max_tokens``, :class:`IncompleteReply` is raised and the chain moves on to
  the next provider.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import anthropic

from llm_lawyer.config import get_settings

# Server-side refusal fallback (beta): "default" routes a declined request to
# a suitable fallback model chosen by Anthropic, so no model list to maintain.
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class IncompleteReply(RuntimeError):
    """Claude stopped without a usable answer (refused, or hit max_tokens)."""


@dataclass(frozen=True)
class ClaudeReply:
    text: str
    model: str  # the model that answered (a fallback model, if one stepped in)
    input_tokens: int  # all prompt tokens, cached or not
    cached_input_tokens: int  # prompt tokens read from the cache
    output_tokens: int


@lru_cache
def _client() -> anthropic.AsyncAnthropic:
    s = get_settings()
    return anthropic.AsyncAnthropic(
        api_key=s.anthropic_api_key,
        timeout=s.anthropic_timeout_seconds,
        max_retries=s.llm_max_retries,
    )


def split_system(messages: list[dict]) -> tuple[str, list[dict]]:
    """Leading ``system`` messages become the system prompt; the rest (the
    user/assistant turns) are passed through unchanged."""
    system: list[str] = []
    i = 0
    while i < len(messages) and messages[i]["role"] == "system":
        system.append(messages[i]["content"])
        i += 1
    return "\n\n".join(system), messages[i:]


def request_kwargs(messages: list[dict]) -> dict[str, Any]:
    s = get_settings()
    system, turns = split_system(messages)
    kwargs: dict[str, Any] = {
        "model": s.anthropic_model,
        "max_tokens": s.anthropic_max_tokens,
        "messages": turns,
        "output_config": {"effort": s.anthropic_effort},
        "betas": [_FALLBACK_BETA],
        "fallbacks": "default",
    }
    if system:
        kwargs["system"] = [
            {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}
        ]
    return kwargs


async def complete(messages: list[dict]) -> ClaudeReply:
    """One Messages API call. Raises the SDK's errors, or
    :class:`IncompleteReply` when there is no complete answer to use."""
    resp = await _client().beta.messages.create(**request_kwargs(messages))

    if resp.stop_reason == "refusal":
        details = getattr(resp, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise IncompleteReply(f"refused ({category or 'no category'})")
    if resp.stop_reason == "max_tokens":
        # A truncated answer (often half a JSON object) is worse than trying
        # the next provider.
        raise IncompleteReply("stopped at max_tokens")

    # Thinking and fallback blocks carry no answer text.
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    usage = resp.usage
    cached = usage.cache_read_input_tokens or 0
    written = usage.cache_creation_input_tokens or 0
    return ClaudeReply(
        text=text,
        model=resp.model,
        input_tokens=usage.input_tokens + cached + written,
        cached_input_tokens=cached,
        output_tokens=usage.output_tokens,
    )
