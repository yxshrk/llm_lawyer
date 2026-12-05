"""Typed application settings loaded from ``.env`` via pydantic-settings.

Single source of truth for all env-backed configuration — Supabase connection
strings, LLM provider keys + models, RAG parameters, CORS origins. Call
:func:`get_settings` anywhere in the backend; the result is memoised.
"""
from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "llm-lawyer"
    environment: Literal["dev", "staging", "prod"] = "dev"
    log_level: str = "INFO"

    # Supabase / Postgres
    supabase_url: str = Field(default="")
    supabase_key: str = Field(default="", description="Service role key")
    supabase_storage_bucket: str = Field(default="docs")
    database_url: str = Field(
        default="",
        description="Async Postgres URL, e.g. postgresql+asyncpg://...",
    )

    # LLM providers — tried in priority order, falling back on quota/auth/connection
    # errors. Providers without an API key are skipped.
    llm_providers: list[str] = Field(
        default_factory=lambda: ["anthropic", "openai", "gemini", "groq"]
    )

    # Claude, via the Anthropic SDK (llm/anthropic_provider.py).
    anthropic_api_key: str = Field(default="")
    anthropic_model: str = Field(default="claude-opus-5-5")
    # How hard Claude thinks (low | medium | high | xhigh | max). Replaces
    # temperature, which current Claude models don't accept.
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # Covers thinking as well as the answer, so it's above llm_max_output_tokens.
    anthropic_max_tokens: int = 16000
    # Thinking makes replies slower than the other providers'; give Claude its own budget.
    anthropic_timeout_seconds: float = 180.0

    openai_api_key: str = Field(default="")
    openai_model: str = Field(default="gpt-5.2")

    gemini_api_key: str = Field(default="")
    gemini_model: str = Field(default="gemini-2.5-flash")

    groq_api_key: str = Field(default="")
    groq_model: str = Field(default="llama-3.3-70b-versatile")

    llm_max_output_tokens: int = 3000  # avoid mid-citation truncation in Q&A
    # Temperature per task; structured JSON tasks want low, narrative tasks higher.
    llm_temp_structured: float = 0.1
    llm_temp_narrative: float = 0.4
    # Per-provider request budget. The OpenAI SDK defaults (600s timeout, 2
    # internal retries) would let one hung provider stall a request for
    # many minutes before the fallback chain ever moves on.
    llm_timeout_seconds: float = 60.0
    llm_max_retries: int = 1
    # Bounded fan-out for the map step of map-reduce summarisation.
    llm_max_concurrency: int = 4

    voyage_api_key: str = Field(default="")
    voyage_model: str = Field(default="voyage-law-2")
    voyage_rerank_model: str = Field(default="rerank-2.5")
    # Fallback embedder, requested at ``embedding_dim`` so it fits the same
    # pgvector column. Its vectors are tagged and never compared with Voyage's.
    openai_embedding_model: str = Field(default="text-embedding-3-small")
    embedding_dim: int = 1024

    # Web search for opposing counsel case research
    tavily_api_key: str = Field(default="")

    # Relevance review reads whole documents; longer ones are split into
    # consecutive windows of about this many tokens, each its own LLM call.
    relevance_window_tokens: int = 6000

    # RAG
    # These are the live chunker defaults — ``chunk_blocks()`` resolves its
    # target/overlap from here when the caller doesn't pass them explicitly.
    # Overlap is 80, not 50: 50 was a stale value from when nothing read these.
    chunk_size_tokens: int = 500
    chunk_overlap_tokens: int = 80
    retrieval_top_k: int = 8

    # CORS
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
