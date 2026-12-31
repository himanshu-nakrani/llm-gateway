"""Composition root for the FastAPI application."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import redis.asyncio as redis

from gateway.config import Settings, get_settings
from gateway.db import create_engine, create_session_factory
from gateway.migrate import apply_incremental_migrations
from gateway.models import Base, utcnow
from gateway.providers import HTTPProviderAdapter, SimulatorAdapter
from gateway.security import Authenticator
from gateway.services.cache import RedisCacheStore
from gateway.services.gateway import DatabaseAuthenticator, GatewayService
from gateway.services.health import RedisHealthStore
from gateway.services.ledger import PostgresLedger
from gateway.services.postgres import PostgresStore
from gateway.services.quota import RedisQuotaStore
from gateway.services.seed import seed_database


@dataclass
class RuntimeResources:
    settings: Settings
    engine: Any
    sessions: Any
    redis: Any
    provider: Any
    store: Any

    async def startup(self) -> None:
        if self.settings.auto_migrate:
            async with self.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            await apply_incremental_migrations(self.engine)
        if self.settings.seed_demo_data:
            await seed_database(self.sessions)
        await self.store.purge_expired_bodies(utcnow())

    async def shutdown(self) -> None:
        close_provider = getattr(self.provider, "aclose", None)
        if callable(close_provider):
            await close_provider()
        close_redis = getattr(self.redis, "aclose", None)
        if callable(close_redis):
            await close_redis()
        await self.engine.dispose()


def build_runtime() -> tuple[GatewayService, Authenticator]:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    sessions = create_session_factory(engine)
    store = PostgresStore(sessions)
    ledger = PostgresLedger(sessions)
    redis_client = redis.from_url(
        settings.redis_url,
        socket_connect_timeout=settings.redis_socket_connect_timeout_seconds,
        socket_timeout=settings.redis_socket_timeout_seconds,
    )
    if settings.simulator_base_url:
        provider: Any = HTTPProviderAdapter(settings.simulator_base_url)
    elif settings.simulator_enabled:
        provider = SimulatorAdapter()
    else:
        raise RuntimeError("no provider adapter is configured")
    resources = RuntimeResources(
        settings=settings,
        engine=engine,
        sessions=sessions,
        redis=redis_client,
        provider=provider,
        store=store,
    )
    service = GatewayService(
        store=store,
        ledger=ledger,
        cache=RedisCacheStore(redis_client),
        provider=provider,
        settings=settings,
        health=RedisHealthStore(redis_client),
        quota=RedisQuotaStore(redis_client) if settings.quota_enabled else None,
        sessions=sessions,
        runtime=resources,
    )
    return service, DatabaseAuthenticator(store)


__all__ = ["RuntimeResources", "build_runtime"]
