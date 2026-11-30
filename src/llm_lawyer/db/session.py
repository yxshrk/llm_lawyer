"""Async engine + session factory.

The engine is created lazily on first use rather than at import time, so
modules that merely *import* the session helpers (route modules, unit tests,
the bench preflight) don't need a reachable ``DATABASE_URL``.
"""
from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from llm_lawyer.config import get_settings


@lru_cache
def get_engine() -> AsyncEngine:
    url = get_settings().database_url
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return create_async_engine(url, echo=False, pool_pre_ping=True)


@lru_cache
def _session_factory() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False, class_=AsyncSession)


def new_session() -> AsyncSession:
    """Open a standalone session — for streaming endpoints, whose generator
    outlives the request-scoped :data:`SessionDep`."""
    return _session_factory()()


async def get_session() -> AsyncIterator[AsyncSession]:
    async with new_session() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]
