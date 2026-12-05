"""The Claude → OpenAI → Gemini → Groq fallback chain.

These are the tests that would have caught the bug where every fallback
provider rejected ``max_completion_tokens`` — the chain looked redundant but
failed the moment it was needed.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError, BadRequestError, RateLimitError

from llm_lawyer.llm import anthropic_provider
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


# --------------------------------------------------------------------------
# Claude (Anthropic SDK)
# --------------------------------------------------------------------------
def _claude_message(text="claude answer", stop_reason="end_turn", category=None):
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking=""),  # never part of the answer
            SimpleNamespace(type="text", text=text),
        ],
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category=category) if category else None,
        model="claude-opus-5-5",
        usage=SimpleNamespace(input_tokens=40, cache_read_input_tokens=900,
                              cache_creation_input_tokens=0, output_tokens=12),
    )


@pytest.fixture
def claude(monkeypatch, settings):
    """Turns Claude on with a fake SDK client; returns the recorded calls."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    llm_client.get_settings.cache_clear()
    calls: list[dict] = []
    outcome: dict = {"reply": _claude_message()}

    async def create(**kwargs):
        calls.append(kwargs)
        if isinstance(outcome["reply"], Exception):
            raise outcome["reply"]
        return outcome["reply"]

    fake = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setattr(anthropic_provider, "_client", lambda: fake)
    return SimpleNamespace(calls=calls, outcome=outcome)


async def test_claude_is_first_when_its_key_is_set(claude, fake):
    providers = fake({"openai": _response("unused")})
    result = await llm_client.chat_completion(
        [{"role": "system", "content": "You review documents."},
         {"role": "user", "content": "Q1"},
         {"role": "assistant", "content": "A1"},
         {"role": "user", "content": "Q2"}],
        task="structured", json_mode=True,
    )
    assert (result.provider, result.text, result.model) == ("anthropic", "claude answer",
                                                             "claude-opus-5-5")
    # All prompt tokens are counted; the cached ones are reported separately.
    assert (result.prompt_tokens, result.cached_prompt_tokens) == (940, 900)
    assert providers.providers_called == []

    [kwargs] = claude.calls
    # The system prompt is a separate, cache-marked field; the turns follow as they were.
    assert kwargs["system"] == [{"type": "text", "text": "You review documents.",
                                 "cache_control": {"type": "ephemeral"}}]
    assert [m["role"] for m in kwargs["messages"]] == ["user", "assistant", "user"]
    assert kwargs["model"] == "claude-opus-5-5"
    assert kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["fallbacks"] == "default" and kwargs["betas"] == [
        "server-side-fallback-2026-07-01"]
    # Current Claude models take no sampling parameters, and there is no JSON mode.
    assert not {"temperature", "top_p", "top_k", "response_format"} & set(kwargs)


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (_claude_message(stop_reason="refusal", category="cyber"), "refused (cyber)"),
        (_claude_message(stop_reason="max_tokens"), "stopped at max_tokens"),
        (_claude_message(text="   "), "empty content"),
        (APIConnectionError(request=_REQ), "Connection error"),
    ],
)
async def test_claude_failures_hand_over_to_the_next_provider(claude, fake, caplog, reply, why):
    claude.outcome["reply"] = reply
    providers = fake({"openai": _response("from openai")})
    result = await llm_client.chat_completion([{"role": "user", "content": "hi"}])
    assert result.provider == "openai" and providers.providers_called == ["openai"]
    assert why in caplog.text


async def test_claude_without_a_system_prompt_sends_none(claude):
    await llm_client.chat_completion([{"role": "user", "content": "hi"}])
    assert "system" not in claude.calls[0]


def test_claude_client_has_its_own_timeout(monkeypatch, settings):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    llm_client.get_settings.cache_clear()
    client = anthropic_provider._client()
    assert client.timeout == settings.anthropic_timeout_seconds
    assert client.max_retries == settings.llm_max_retries
