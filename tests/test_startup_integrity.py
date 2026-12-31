"""P0 database-integrity checks for managed and automatic fresh startup.

The destructive reset is guarded to one explicitly disposable database name.
No development or production database may be used for this module.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from gateway.api.deps import build_runtime
from gateway.config import get_settings
from gateway.contracts import DataClass
from gateway.db import create_engine

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
DISPOSABLE_DATABASE_PREFIX = "llm_gateway_test"
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to the disposable startup-integrity database",
)
TRIGGERS = {
    "route_policy_revision_immutable",
    "reservation_single_transition",
    "event_outbox_append_only",
    "audit_event_append_only",
}
GENERATE_KEY = "dev-generate-key-0123456789abcdef0123456789abcdef"
ADMIN_KEY = "dev-admin-key-0123456789abcdef0123456789abcdef"


def require_disposable_url() -> str:
    assert TEST_DATABASE_URL is not None
    database = make_url(TEST_DATABASE_URL).database or ""
    if not database.startswith(DISPOSABLE_DATABASE_PREFIX):
        raise RuntimeError(
            f"refusing to reset schema outside a disposable {DISPOSABLE_DATABASE_PREFIX}* database"
        )
    return TEST_DATABASE_URL


async def reset_schema() -> None:
    engine = create_engine(require_disposable_url())
    try:
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()


@asynccontextmanager
async def fresh_runtime() -> AsyncIterator[tuple[Any, Any]]:
    await reset_schema()
    environment = {
        "DATABASE_URL": require_disposable_url(),
        "AUTO_MIGRATE": "true",
        "SEED_DEMO_DATA": "true",
        "QUOTA_ENABLED": "false",
        "SIMULATOR_ENABLED": "true",
        "SIMULATOR_BASE_URL": "",
        "GATEWAY_GENERATE_KEY": GENERATE_KEY,
        "GATEWAY_ADMIN_KEY": ADMIN_KEY,
    }
    with patch.dict(os.environ, environment, clear=False):
        get_settings.cache_clear()
        service, _authenticator = build_runtime()
        resources = service.runtime
        assert resources is not None
        try:
            await resources.startup()
            yield service, resources
        finally:
            await resources.shutdown()
            get_settings.cache_clear()


async def trigger_names(connection: Any) -> set[str]:
    rows = await connection.execute(text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal"))
    return set(rows.scalars().all())


@pytest.mark.asyncio
async def test_managed_baseline_installs_integrity_triggers() -> None:
    # Arrange: reset the disposable schema and apply the managed baseline SQL.
    await reset_schema()
    engine = create_engine(require_disposable_url())
    connection = await engine.connect()
    try:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        raw = await connection.get_raw_connection()
        sql = Path("migrations/001_initial.sql").read_text(encoding="utf-8")
        await raw.driver_connection.execute(sql)

        # Assert: the control proves all four integrity triggers are detectable.
        assert await trigger_names(connection) == TRIGGERS
    finally:
        await connection.close()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-003: fresh automatic startup omits policy immutability trigger",
    strict=True,
)
async def test_fresh_startup_enforces_policy_revision_immutability() -> None:
    # Arrange: automatic startup creates and seeds a fresh ORM schema.
    async with fresh_runtime() as (_service, resources):
        # Assert: direct SQL cannot rewrite immutable revision content either.
        with pytest.raises(DBAPIError, match="immutable"):
            async with resources.engine.begin() as connection:
                await connection.execute(
                    text(
                        "UPDATE route_policy SET document = '{}'::jsonb "
                        "WHERE name = 'faq-public' AND revision = 1"
                    )
                )


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-003: fresh automatic startup omits append-only triggers",
    strict=True,
)
@pytest.mark.parametrize("table", ["event_outbox", "audit_event"])
async def test_fresh_startup_enforces_append_only_records(table: str) -> None:
    # Arrange: create one legitimate record through the public store methods.
    async with fresh_runtime() as (service, resources):
        if table == "event_outbox":
            await service.store.get_or_create_request(
                request_id="req_integrity",
                tenant_id="tenant-dev",
                policy_name="faq-public",
                policy_revision=1,
                task_type="general",
                data_class=DataClass.PUBLIC,
                idempotency_key=None,
                request_hash=None,
                correlation_id="corr_integrity",
                trace_id="trace_integrity",
            )
            await service.store.append_event(
                request_id="req_integrity",
                event_type="integrity.test",
                payload={"value": 1},
                trace_id="trace_integrity",
            )
            statement = "UPDATE event_outbox SET payload = '{}'::jsonb"
        else:
            await service.store.record_audit_event(
                actor_id="test-admin",
                action="integrity.test",
                resource_type="request",
                resource_id="req_integrity",
                tenant_id="tenant-dev",
                payload={"value": 1},
                trace_id="trace_integrity",
            )
            statement = "UPDATE audit_event SET action = 'changed'"

        # Assert: neither app-generated nor direct SQL mutation can rewrite history.
        with pytest.raises(DBAPIError, match="append-only"):
            async with resources.engine.begin() as connection:
                await connection.execute(text(statement))
