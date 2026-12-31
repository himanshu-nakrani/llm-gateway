"""Apply idempotent incremental migrations during application startup.

``Base.metadata.create_all`` remains useful for creating missing tables in local
and test environments, but it never alters an existing table.  The incremental
scripts are therefore run after it; their ``IF NOT EXISTS`` guards make this
safe on both fresh and upgraded databases.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

_MIGRATION_DIR = Path(__file__).resolve().parent.parent / "migrations"
_INCREMENTAL_MIGRATIONS = (
    "002_separate_replay_bodies.sql",
    "003_policy_deployment_version.sql",
)


async def apply_incremental_migrations(engine: AsyncEngine) -> None:
    """Run each incremental script in its own transaction on autocommit."""

    connection = await engine.connect()
    try:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        raw = await connection.get_raw_connection()
        driver: Any = raw.driver_connection
        for filename in _INCREMENTAL_MIGRATIONS:
            sql = (_MIGRATION_DIR / filename).read_text(encoding="utf-8")
            # asyncpg accepts a complete SQL script, including its explicit
            # BEGIN/COMMIT and PL/pgSQL bodies, without statement splitting.
            await driver.execute(sql)
    finally:
        await connection.close()


__all__ = ["apply_incremental_migrations"]
