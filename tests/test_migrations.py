"""Postgres upgrade tests for incremental and automatic migrations."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import text

from gateway.api.deps import RuntimeResources
from gateway.config import Settings
from gateway.db import create_engine, create_session_factory
from gateway.migrate import apply_incremental_migrations
from gateway.models import Base
from gateway.services.gateway import DatabaseAuthenticator
from gateway.services.postgres import PostgresStore
from gateway.services.seed import seed_database

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a disposable Postgres database",
)

_GENERATE_KEY = "dev-generate-key-0123456789abcdef0123456789abcdef"
_ADMIN_KEY = "dev-admin-key-0123456789abcdef0123456789abcdef"


class _Closeable:
    async def aclose(self) -> None:
        return None


async def _reset(engine) -> None:
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.exec_driver_sql(
            "DROP TABLE IF EXISTS gateway_schema_migration CASCADE"
        )


@pytest_asyncio.fixture
async def engine():
    assert TEST_DATABASE_URL is not None
    engine = create_engine(TEST_DATABASE_URL)
    await _reset(engine)
    try:
        yield engine
    finally:
        await _reset(engine)
        await engine.dispose()


async def _drop_early_schema_columns(engine) -> None:
    """Simulate the original 001 schema using the current table definitions."""

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        for table, columns in {
            "tenant": (
                "default_data_class",
                "access_scope",
                "quota_per_minute",
                "logging_enabled",
            ),
            "request": (
                "trace_id",
                "decision_document",
                "response_body",
                "response_body_expires_at",
                "replay_body",
                "replay_body_expires_at",
            ),
            "route_policy": ("deployment_version",),
        }.items():
            for column in columns:
                await connection.exec_driver_sql(
                    f'ALTER TABLE {table} DROP COLUMN IF EXISTS {column} CASCADE'
                )
        await connection.exec_driver_sql(
            "DROP TABLE IF EXISTS gateway_schema_migration CASCADE"
        )


@pytest.mark.asyncio
async def test_startup_upgrades_early_schema_before_seed_and_authentication(
    engine,
) -> None:
    await _drop_early_schema_columns(engine)
    sessions = create_session_factory(engine)
    settings = Settings(
        database_url=TEST_DATABASE_URL,
        auto_migrate=True,
        seed_demo_data=True,
        quota_enabled=False,
    )
    runtime = RuntimeResources(
        settings=settings,
        engine=engine,
        sessions=sessions,
        redis=_Closeable(),
        provider=_Closeable(),
        store=PostgresStore(sessions),
    )
    with patch.dict(
        os.environ,
        {"GATEWAY_GENERATE_KEY": _GENERATE_KEY, "GATEWAY_ADMIN_KEY": _ADMIN_KEY},
    ):
        await runtime.startup()
        try:
            auth = await DatabaseAuthenticator(runtime.store).authenticate(
                f"Bearer {_GENERATE_KEY}"
            )
            assert auth.tenant_id == "tenant-dev"
            async with sessions() as session:
                columns = set(
                    (
                        await session.execute(
                            text(
                                """
                                SELECT table_name, column_name
                                FROM information_schema.columns
                                WHERE table_schema = 'public'
                                  AND ((table_name = 'tenant' AND column_name IN
                                        ('default_data_class', 'access_scope', 'quota_per_minute', 'logging_enabled'))
                                    OR (table_name = 'request' AND column_name IN
                                        ('trace_id', 'decision_document', 'response_body',
                                         'response_body_expires_at', 'replay_body', 'replay_body_expires_at'))
                                    OR (table_name = 'route_policy' AND column_name = 'deployment_version'))
                                """
                            )
                        )
                    ).all()
                )
            assert len(columns) == 11, columns
        finally:
            await runtime.shutdown()


@pytest.mark.asyncio
async def test_markerless_migration_preserves_split_bodies_and_is_rerunnable(
    engine,
) -> None:
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = create_session_factory(engine)
    with patch.dict(
        os.environ,
        {"GATEWAY_GENERATE_KEY": _GENERATE_KEY, "GATEWAY_ADMIN_KEY": _ADMIN_KEY},
    ):
        await seed_database(sessions)
    async with sessions.begin() as session:
        await session.execute(
            text(
                """
                INSERT INTO request (
                    id, tenant_id, policy_name, policy_revision, task_type, data_class,
                    idempotency_key, request_hash, correlation_id, response_body,
                    response_body_expires_at, replay_body, replay_body_expires_at
                ) VALUES
                ('req_split', 'tenant-dev', 'faq-public', 1, 'faq', 'public',
                 'split-key', repeat('x', 64), 'corr_split', 'redacted debug',
                 now() + interval '1 day', 'exact replay', now() + interval '1 day'),
                ('req_legacy', 'tenant-dev', 'faq-public', 1, 'faq', 'public',
                 'legacy-key', repeat('y', 64), 'corr_legacy', 'legacy dual-use',
                 now() + interval '1 day', NULL, NULL)
                """
            )
        )

    await apply_incremental_migrations(engine)
    await apply_incremental_migrations(engine)

    async with sessions() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, response_body, replay_body
                    FROM request WHERE id IN ('req_split', 'req_legacy') ORDER BY id
                    """
                )
            )
        ).all()
    assert [tuple(row) for row in rows] == [
        ("req_legacy", None, "legacy dual-use"),
        ("req_split", "redacted debug", "exact replay"),
    ]
