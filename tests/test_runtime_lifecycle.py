"""Startup and shutdown ownership tests using only in-memory fakes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from gateway import bootstrap
from gateway.api.deps import RuntimeResources, build_runtime
from gateway.api.main import create_app
from gateway.config import Settings


class StartupError(RuntimeError):
    pass


class CleanupError(RuntimeError):
    pass


class CloseResource:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        if self.error is not None:
            raise self.error


class FakeConnection:
    def __init__(self) -> None:
        self.run_sync_calls = 0

    async def run_sync(self, _operation: Any) -> None:
        self.run_sync_calls += 1


class FakeBegin:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection

    async def __aenter__(self) -> FakeConnection:
        return self.connection

    async def __aexit__(self, *_args: object) -> None:
        return None


class FakeEngine:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.connection = FakeConnection()
        self.dispose_calls = 0

    def begin(self) -> FakeBegin:
        return FakeBegin(self.connection)

    async def dispose(self) -> None:
        self.dispose_calls += 1
        if self.error is not None:
            raise self.error


class FakeStore:
    def __init__(self, purge_error: Exception | None = None) -> None:
        self.purge_error = purge_error
        self.purge_calls = 0

    async def purge_expired_bodies(self, _now: Any) -> None:
        self.purge_calls += 1
        if self.purge_error is not None:
            raise self.purge_error


def make_runtime(
    *,
    purge_error: Exception | None = None,
    provider_error: Exception | None = None,
    redis_error: Exception | None = None,
    engine_error: Exception | None = None,
) -> tuple[RuntimeResources, CloseResource, CloseResource, FakeEngine, FakeStore]:
    provider = CloseResource(provider_error)
    redis = CloseResource(redis_error)
    engine = FakeEngine(engine_error)
    store = FakeStore(purge_error)
    runtime = RuntimeResources(
        settings=Settings(
            auto_migrate=True,
            seed_demo_data=True,
            quota_enabled=False,
        ),
        engine=engine,
        sessions=object(),
        redis=redis,
        provider=provider,
        store=store,  # type: ignore[arg-type]
    )
    return runtime, provider, redis, engine, store


def migration_and_seed_patches(stage: str, error: Exception) -> tuple[Any, Any]:
    return (
        patch(
            "gateway.api.deps.apply_incremental_migrations",
            new=AsyncMock(side_effect=error if stage == "migration" else None),
        ),
        patch(
            "gateway.api.deps.seed_database",
            new=AsyncMock(side_effect=error if stage == "seed" else None),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["migration", "seed", "purge"])
@pytest.mark.xfail(
    reason="PRODUCT-010: lifespan startup failure leaks allocated resources", strict=True
)
async def test_startup_failure_closes_allocated_resources_once_and_preserves_error(
    stage: str,
) -> None:
    error = StartupError(f"{stage} failed")
    runtime, provider, redis, engine, _store = make_runtime(
        purge_error=error if stage == "purge" else None
    )
    migration_patch, seed_patch = migration_and_seed_patches(stage, error)

    app = create_app(service=SimpleNamespace(runtime=runtime), authenticator=object())
    with migration_patch, seed_patch, pytest.raises(RuntimeError) as caught:
        async with app.router.lifespan_context(app):
            pass

    assert caught.value is error
    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-010: startup cleanup is skipped and can mask resource failures", strict=True
)
async def test_startup_error_is_preserved_when_every_cleanup_operation_fails() -> None:
    startup_error = StartupError("purge failed")
    runtime, provider, redis, engine, _store = make_runtime(
        purge_error=startup_error,
        provider_error=CleanupError("provider close failed"),
        redis_error=CleanupError("redis close failed"),
        engine_error=CleanupError("engine disposal failed"),
    )
    migration_patch, seed_patch = migration_and_seed_patches("purge", startup_error)

    app = create_app(service=SimpleNamespace(runtime=runtime), authenticator=object())
    with migration_patch, seed_patch, pytest.raises(RuntimeError) as caught:
        async with app.router.lifespan_context(app):
            pass

    assert caught.value is startup_error
    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@pytest.mark.asyncio
@pytest.mark.xfail(reason="PRODUCT-010: lifespan startup failure performs no cleanup", strict=True)
async def test_lifespan_startup_failure_does_not_double_cleanup() -> None:
    startup_error = StartupError("migration failed")
    runtime, provider, redis, engine, _store = make_runtime()
    migration_patch, seed_patch = migration_and_seed_patches("migration", startup_error)
    app = create_app(service=SimpleNamespace(runtime=runtime), authenticator=object())

    with migration_patch, seed_patch, pytest.raises(RuntimeError) as caught:
        async with app.router.lifespan_context(app):
            pass

    assert caught.value is startup_error
    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@pytest.mark.asyncio
@pytest.mark.xfail(reason="PRODUCT-010: bootstrap startup failure performs no cleanup", strict=True)
async def test_bootstrap_startup_failure_uses_the_same_cleanup_ownership() -> None:
    startup_error = StartupError("seed failed")
    runtime, provider, redis, engine, _store = make_runtime()
    migration_patch, seed_patch = migration_and_seed_patches("seed", startup_error)

    with (
        migration_patch,
        seed_patch,
        patch(
            "gateway.bootstrap.build_runtime",
            return_value=(SimpleNamespace(runtime=runtime), object()),
        ),
        pytest.raises(RuntimeError) as caught,
    ):
        await bootstrap.main()

    assert caught.value is startup_error
    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@pytest.mark.asyncio
async def test_successful_shutdown_closes_each_resource_exactly_once() -> None:
    runtime, provider, redis, engine, _store = make_runtime()

    await runtime.shutdown()

    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-010: provider close failure skips Redis and engine cleanup", strict=True
)
async def test_provider_close_failure_does_not_skip_redis_or_engine() -> None:
    close_error = CleanupError("provider close failed")
    runtime, provider, redis, engine, _store = make_runtime(provider_error=close_error)

    with pytest.raises(RuntimeError) as caught:
        await runtime.shutdown()

    assert caught.value is close_error
    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@pytest.mark.asyncio
@pytest.mark.xfail(reason="PRODUCT-010: Redis close failure skips engine disposal", strict=True)
async def test_redis_close_failure_does_not_skip_engine_disposal() -> None:
    close_error = CleanupError("redis close failed")
    runtime, provider, redis, engine, _store = make_runtime(redis_error=close_error)

    with pytest.raises(RuntimeError) as caught:
        await runtime.shutdown()

    assert caught.value is close_error
    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@pytest.mark.asyncio
async def test_engine_disposal_failure_is_propagated_after_clients_close() -> None:
    disposal_error = CleanupError("engine disposal failed")
    runtime, provider, redis, engine, _store = make_runtime(engine_error=disposal_error)

    with pytest.raises(RuntimeError) as caught:
        await runtime.shutdown()

    assert caught.value is disposal_error
    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@pytest.mark.asyncio
@pytest.mark.xfail(reason="PRODUCT-010: shutdown stops at the first cleanup failure", strict=True)
async def test_first_shutdown_error_is_preserved_when_later_cleanup_also_fails() -> None:
    provider_error = CleanupError("provider close failed")
    runtime, provider, redis, engine, _store = make_runtime(
        provider_error=provider_error,
        redis_error=CleanupError("redis close failed"),
        engine_error=CleanupError("engine disposal failed"),
    )

    with pytest.raises(RuntimeError) as caught:
        await runtime.shutdown()

    assert caught.value is provider_error
    assert provider.close_calls == 1
    assert redis.close_calls == 1
    assert engine.dispose_calls == 1


@contextmanager
def fake_runtime_construction(
    settings: Settings, engine: FakeEngine, redis: CloseResource
) -> Iterator[None]:
    with (
        patch("gateway.api.deps.get_settings", return_value=settings),
        patch("gateway.api.deps.create_engine", return_value=engine),
        patch("gateway.api.deps.create_session_factory", return_value=object()),
        patch("gateway.api.deps.redis.from_url", return_value=redis),
    ):
        yield


def no_provider_settings() -> Settings:
    return Settings(
        simulator_enabled=False,
        simulator_base_url=None,
        auto_migrate=False,
        seed_demo_data=False,
        quota_enabled=False,
    )


@pytest.mark.xfail(
    reason="PRODUCT-010: no-provider construction leaks engine and Redis", strict=True
)
def test_no_provider_construction_closes_engine_and_redis_exactly_once() -> None:
    engine = FakeEngine()
    redis = CloseResource()

    with (
        fake_runtime_construction(no_provider_settings(), engine, redis),
        pytest.raises(RuntimeError) as caught,
    ):
        build_runtime()

    assert type(caught.value) is RuntimeError
    assert str(caught.value) == "no provider adapter is configured"
    assert engine.dispose_calls == 1
    assert redis.close_calls == 1


@pytest.mark.xfail(reason="PRODUCT-010: no-provider construction performs no cleanup", strict=True)
def test_no_provider_error_is_preserved_when_cleanup_also_fails() -> None:
    engine = FakeEngine(CleanupError("engine disposal failed"))
    redis = CloseResource(CleanupError("redis close failed"))

    with (
        fake_runtime_construction(no_provider_settings(), engine, redis),
        pytest.raises(RuntimeError) as caught,
    ):
        build_runtime()

    assert type(caught.value) is RuntimeError
    assert str(caught.value) == "no provider adapter is configured"
    assert engine.dispose_calls == 1
    assert redis.close_calls == 1
