"""Async engine and session factories configured by ``DATABASE_URL``."""

from __future__ import annotations

import os

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

SessionFactory = async_sessionmaker[AsyncSession]


def _async_url(database_url: str) -> str:
    if database_url.startswith("postgres://"):
        return "postgresql+asyncpg://" + database_url.removeprefix("postgres://")
    if database_url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + database_url.removeprefix("postgresql://")
    return database_url


def create_engine(database_url: str | None = None, **kwargs: object) -> AsyncEngine:
    """Create an async engine, defaulting to the required ``DATABASE_URL``.

    Plain Postgres URLs are normalized to the ``asyncpg`` driver.  No engine is
    created at import time, so importing the models never requires configuration.
    """

    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is required to create the gateway database engine")
    kwargs.setdefault("pool_pre_ping", True)
    return create_async_engine(_async_url(url), **kwargs)


def create_session_factory(engine: AsyncEngine) -> SessionFactory:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def session_factory_for(bind: AsyncEngine | SessionFactory) -> SessionFactory:
    """Accept either an engine or an existing factory at repository boundaries."""

    if isinstance(bind, AsyncEngine):
        return create_session_factory(bind)
    return bind


def create_db() -> tuple[AsyncEngine, SessionFactory]:
    engine = create_engine()
    return engine, create_session_factory(engine)


__all__ = [
    "SessionFactory",
    "create_db",
    "create_engine",
    "create_session_factory",
    "session_factory_for",
]
