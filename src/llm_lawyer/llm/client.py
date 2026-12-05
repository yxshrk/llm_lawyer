"""Multi-provider LLM client: Claude → OpenAI → Gemini → Groq fallback.

Claude is called through the official Anthropic SDK
(:mod:`llm_lawyer.llm.anthropic_provider`). OpenAI, Gemini and Groq all
speak the OpenAI Chat Completions protocol (Gemini and Groq expose
OpenAI-compatible endpoints), so one AsyncOpenAI instance per provider,
each with its own base_url and api_key, handles those three.

:func:`chat_completion` iterates :attr:`Settings.llm_providers` in order and
falls back on any SDK-level failure or an empty response. Callers pass
``task="structured"`` for JSON outputs (low temperature) or ``"narrative"``
for memos/chat (higher temperature); ``json_mode=True`` asks the provider for
strict JSON via ``response_format``. (Claude takes neither: it samples with
its defaults, and its prompts carry the JSON instruction.)

Each provider gets a bounded timeout and retry budget
(:attr:`Settings.llm_timeout_seconds` / :attr:`Settings.llm_max_retries`) so
a hung provider hands over to the next one in seconds, not minutes.
"""
import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from openai import APIError, AsyncOpenAI

from llm_lawyer.config import get_settings
from llm_lawyer.llm import anthropic_provider

logger = logging.getLogger(__name__)

Task = Literal["structured", "narrative"]


@dataclass
class ChatResult:
    text: str
    provider: str
    model: str
    prompt_tokens: int
    cached_prompt_tokens: int
    completion_tokens: int


# Providers reached through the OpenAI SDK; "anthropic" has its own adapter.
PROVIDER_BASE_URLS: dict[str, str | None] = {
    "openai": None,  # default api.openai.com
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "groq": "https://api.groq.com/openai/v1",
}


def _provider_key(provider: str) -> str:
    s = get_settings()
    return {
        "anthropic": s.anthropic_api_key,
        "openai": s.openai_api_key,
        "gemini": s.gemini_api_key,
        "groq": s.groq_api_key,
    }.get(provider, "")


def _provider_model(provider: str) -> str:
    s = get_settings()
    return {
        "openai": s.openai_model,
        "gemini": s.gemini_model,
        "groq": s.groq_model,
    }.get(provider, "")


@lru_cache
def _client_for(provider: str) -> AsyncOpenAI:
    s = get_settings()
    return AsyncOpenAI(
        api_key=_provider_key(provider),
        base_url=PROVIDER_BASE_URLS[provider],
        timeout=s.llm_timeout_seconds,
        max_retries=s.llm_max_retries,
    )


def configured_providers() -> list[str]:
    """Providers from settings, in priority order, that have an API key."""
    s = get_settings()
    known = {"anthropic", *PROVIDER_BASE_URLS}
    return [p for p in s.llm_providers if p in known and _provider_key(p)]


def _request_kwargs(
    provider: str, messages: list[dict], temperature: float, json_mode: bool
) -> dict:
    s = get_settings()
    kwargs: dict = {
        "model": _provider_model(provider),
        "messages": messages,
        "temperature": temperature,
    }
    # OpenAI's current API takes ``max_completion_tokens``; Gemini's compat
    # endpoint and Groq only accept ``max_tokens``. Sending the wrong one is a
    # BadRequestError on every fallback provider — the bug that once made this
    # whole chain decorative. Covered by tests/test_llm_client.py.
    if provider == "openai":
        kwargs["max_completion_tokens"] = s.llm_max_output_tokens
    else:
        kwargs["max_tokens"] = s.llm_max_output_tokens
    if json_mode and provider in ("openai", "gemini"):
        # Groq's JSON mode is model-dependent; prompts already demand JSON and
        # every caller parses defensively via ``extract_json``.
        kwargs["response_format"] = {"type": "json_object"}
    return kwargs


async def chat_completion(
    messages: list[dict],
    *,
    task: Task = "narrative",
    json_mode: bool = False,
) -> ChatResult:
    """Try providers in priority order, falling back on failure.

    A provider is skipped on any SDK error (rate limit, auth, timeout, 4xx/5xx)
    or on a 200 whose content is empty. Trade-off: falling through on a 400
    means a malformed request is retried against every provider and surfaces
    as the *last* provider's error — uptime is preferred over diagnostic
    precision here, and each failure is logged with its provider.

    Raises the last provider's exception if every provider fails.
    """
    providers = configured_providers()
    if not providers:
        raise RuntimeError(
            "No LLM provider configured — set ANTHROPIC_API_KEY, OPENAI_API_KEY, "
            "GEMINI_API_KEY, or GROQ_API_KEY"
        )

    s = get_settings()
    temperature = s.llm_temp_structured if task == "structured" else s.llm_temp_narrative

    last_err: Exception | None = None
    for provider in providers:
        if provider == "anthropic":
            try:
                reply = await anthropic_provider.complete(messages)
            except Exception as e:  # noqa: BLE001 — any failure hands over to the next provider
                logger.warning(
                    "LLM provider anthropic failed (%s: %s); trying next",
                    type(e).__name__, str(e)[:200],
                )
                last_err = e
                continue
            if not reply.text:
                logger.warning("LLM provider anthropic returned empty content; trying next")
                last_err = RuntimeError("anthropic: empty response")
                continue
            return ChatResult(
                text=reply.text,
                provider="anthropic",
                model=reply.model,
                prompt_tokens=reply.input_tokens,
                cached_prompt_tokens=reply.cached_input_tokens,
                completion_tokens=reply.output_tokens,
            )

        kwargs = _request_kwargs(provider, messages, temperature, json_mode)
        try:
            resp = await _client_for(provider).chat.completions.create(**kwargs)
        except APIError as e:
            logger.warning(
                "LLM provider %s failed (%s: %s); trying next",
                provider, type(e).__name__, str(e)[:200],
            )
            last_err = e
            continue
        except Exception as e:  # noqa: BLE001 — unknown SDK errors must not skip the fallback
            logger.warning(
                "LLM provider %s raised unexpected %s (%s); trying next",
                provider, type(e).__name__, str(e)[:200],
            )
            last_err = e
            continue

        text = (resp.choices[0].message.content or "").strip() if resp.choices else ""
        if not text:
            logger.warning("LLM provider %s returned empty content; trying next", provider)
            last_err = RuntimeError(f"{provider}: empty response")
            continue

        usage = resp.usage
        details = getattr(usage, "prompt_tokens_details", None) if usage else None
        return ChatResult(
            text=text,
            provider=provider,
            model=resp.model,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            cached_prompt_tokens=(getattr(details, "cached_tokens", 0) or 0) if details else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
        )

    assert last_err is not None
    raise last_err
