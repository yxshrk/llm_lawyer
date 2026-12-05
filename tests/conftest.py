"""Shared fixtures.

Three tiers of tests live here:

* **unit** (default) — no network, no database. LLM and embedding calls are
  replaced with fakes via the ``settings`` fixture + monkeypatching.
* **db** — integration tests against a real, migrated Postgres+pgvector
  given by ``TEST_DATABASE_URL`` (CI provides one). Skipped when unset.
* **e2e** — the full product against live infra and real model keys; skipped
  unless preflight passes.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from llm_lawyer import config
from llm_lawyer.bench.harness import preflight
from llm_lawyer.db import session as db_session
from llm_lawyer.llm import anthropic_provider
from llm_lawyer.llm import client as llm_client
from llm_lawyer.rag import embeddings


def _clear_caches() -> None:
    for fn in (
        config.get_settings,
        llm_client._client_for,
        embeddings._voyage,
        embeddings._openai,
        anthropic_provider._client,
        db_session.get_engine,
        db_session._session_factory,
    ):
        # A test may have monkeypatched one of these with a plain fake.
        getattr(fn, "cache_clear", lambda: None)()


@pytest.fixture
def settings(monkeypatch, tmp_path):
    """Deterministic settings with fake keys, isolated from any local .env."""
    monkeypatch.chdir(tmp_path)  # pydantic-settings reads .env from the cwd
    env = {
        # Claude stays off unless a test turns it on, so a real key in the
        # shell never reaches a test.
        "ANTHROPIC_API_KEY": "",
        "OPENAI_API_KEY": "sk-test",
        "GEMINI_API_KEY": "gm-test",
        "GROQ_API_KEY": "gq-test",
        "VOYAGE_API_KEY": "vo-test",
        "DATABASE_URL": os.environ.get("TEST_DATABASE_URL", ""),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(embeddings, "_voyage_skip_until", 0.0)
    _clear_caches()
    yield config.get_settings()
    _clear_caches()


@pytest.fixture(scope="session")
def preflight_result():
    return asyncio.run(preflight())


@pytest.fixture(scope="session")
def require_live(preflight_result):
    if not preflight_result.ok:
        pytest.skip("live infra unavailable: " + "; ".join(preflight_result.problems))
    return True
