"""The OpenAI → Gemini → Groq fallback chain.

These are the tests that would have caught the bug where every fallback
provider rejected ``max_completion_tokens`` — the chain looked redundant but
failed the moment it was needed.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError, BadRequestError, RateLimitError

from llm_lawyer.llm import client as llm_client

_REQ = httpx.Request("POST", "https://llm.test/v1/chat/completions")


def _rate_limited() -> RateLimitError:
    return RateLimitError("slow down", response=httpx.Response(429, request=_REQ), body=None)


def _bad_request() -> BadRequestError:
    return BadRequestError("bad kwarg", response=httpx.Response(400, request=_REQ), body=None)


def _response(content: str | None, model: str = "m", cached: int = 0):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        model=model,
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=10,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
        ),
    )


class FakeProviders:
    """Stands in for ``_client_for``; scripts one outcome per provider."""

    def __init__(self, outcomes: dict[str, object]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, provider: str):
        async def create(**kwargs):
            self.calls.append((provider, kwargs))
            outcome = self.outcomes[provider]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    @property
    def providers_called(self) -> list[str]:
        return [p for p, _ in self.calls]


@pytest.fixture
def fake(monkeypatch, settings):
    def install(outcomes):
        providers = FakeProviders(outcomes)
        monkeypatch.setattr(llm_client, "_client_for", providers)
        return providers

    return install


async def test_primary_success_does_not_touch_fallbacks(fake):
    providers = fake({"openai": _response("hello", cached=64)})
    result = await llm_client.chat_completion([{"role": "user", "content": "hi"}])
    assert result.text == "hello"
    assert result.provider == "openai"
    assert result.cached_prompt_tokens == 64
    assert providers.providers_called == ["openai"]


async def test_falls_back_through_the_chain_in_priority_order(fake):
    providers = fake(
        {
            "openai": _rate_limited(),
            "gemini": APIConnectionError(request=_REQ),
            "groq": _response("from groq"),
        }
    )
    result = await llm_client.chat_completion([{"role": "user", "content": "hi"}])
    assert result.provider == "groq"
    assert providers.providers_called == ["openai", "gemini", "groq"]


async def test_each_provider_gets_the_token_limit_kwarg_it_accepts(fake, settings):
    providers = fake(
        {"openai": _rate_limited(), "gemini": _rate_limited(), "groq": _response("ok")}
    )
    await llm_client.chat_completion([{"role": "user", "content": "hi"}])
    kwargs = dict(providers.calls)
    assert kwargs["openai"]["max_completion_tokens"] == settings.llm_max_output_tokens
    assert "max_tokens" not in kwargs["openai"]
    for compat in ("gemini", "groq"):
        assert kwargs[compat]["max_tokens"] == settings.llm_max_output_tokens
        assert "max_completion_tokens" not in kwargs[compat]


async def test_empty_200_is_a_failure_not_a_success(fake):
    providers = fake({"openai": _response("   "), "gemini": _response("real answer")})
    result = await llm_client.chat_completion([{"role": "user", "content": "hi"}])
    assert result.text == "real answer"
    assert providers.providers_called == ["openai", "gemini"]


async def test_all_providers_failing_raises_the_last_error(fake):
    fake({"openai": _rate_limited(), "gemini": _rate_limited(), "groq": _bad_request()})
    with pytest.raises(BadRequestError):
        await llm_client.chat_completion([{"role": "user", "content": "hi"}])


async def test_task_selects_temperature_and_json_mode_is_provider_aware(fake, settings):
    providers = fake({"openai": _rate_limited(), "gemini": _rate_limited(), "groq": _response("{}")})
    await llm_client.chat_completion([{"role": "user", "content": "json"}], task="structured", json_mode=True)
    kwargs = dict(providers.calls)
    assert {k["temperature"] for k in kwargs.values()} == {settings.llm_temp_structured}
    assert kwargs["openai"]["response_format"] == {"type": "json_object"}
    assert kwargs["gemini"]["response_format"] == {"type": "json_object"}
    assert "response_format" not in kwargs["groq"]


async def test_providers_without_keys_are_skipped(fake, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    llm_client.get_settings.cache_clear()
    providers = fake({"gemini": _response("ok")})
    await llm_client.chat_completion([{"role": "user", "content": "hi"}])
    assert providers.providers_called == ["gemini"]


def test_clients_have_bounded_timeouts(settings):
    client = llm_client._client_for("openai")
    assert client.timeout == settings.llm_timeout_seconds
    assert client.max_retries == settings.llm_max_retries
