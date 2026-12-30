"""Postgres ledger concurrency tests.

Set ``TEST_DATABASE_URL`` to a disposable Postgres database (never a development
or production database).  The fixture drops and recreates only this project's
tables.  These tests intentionally do not use SQLite: the final-unit race proof
requires Postgres row locks and MVCC behavior.
"""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.contracts import BudgetExceeded, DataClass, PolicyDocument, Reservation
from gateway.db import create_engine, create_session_factory
from gateway.models import (
    Attempt,
    Base,
    Budget,
    Endpoint,
    Request,
    Reservation as ReservationRow,
    RoutePolicy,
    Tenant,
)
from gateway.services.ledger import PostgresLedger, SettlementConflict
from gateway.services.postgres import PostgresStore

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a disposable Postgres database",
)


@pytest_asyncio.fixture
async def sessions() -> async_sessionmaker[AsyncSession]:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not configured")
    engine = create_engine(TEST_DATABASE_URL)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    async with factory.begin() as session:
        session.add(Tenant(id="tenant-test", name="Ledger test tenant", status="active"))
        session.add(
            RoutePolicy(
                name="policy-test",
                revision=1,
                document=PolicyDocument(eligible_endpoints=["endpoint-test"]).model_dump(
                    mode="json"
                ),
                cohort_percent=100,
                is_current=True,
                created_by="ledger-test",
            )
        )
        session.add(
            Endpoint(
                id="endpoint-test",
                provider="simulator",
                model="simulator-test",
                regions=[],
                data_classes=["public"],
                max_context=8192,
                supports_tools=False,
                supports_schema=False,
                enabled=True,
            )
        )
        session.add(
            Budget(
                tenant_id="tenant-test",
                period="monthly",
                limit_usd=Decimal("1.00"),
                available_usd=Decimal("1.00"),
            )
        )
    try:
        yield factory
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


async def _attempt(sessions: async_sessionmaker[AsyncSession], suffix: str) -> None:
    store = PostgresStore(sessions)
    request_id = f"req-{suffix}"
    await store.get_or_create_request(
        request_id=request_id,
        tenant_id="tenant-test",
        policy_name="policy-test",
        policy_revision=1,
        task_type="general",
        data_class=DataClass.PUBLIC,
        idempotency_key=None,
        request_hash=None,
        correlation_id=f"corr-{suffix}",
    )
    await store.record_attempt(
        attempt_id=f"att-{suffix}",
        request_id=request_id,
        ordinal=0,
        endpoint_id="endpoint-test",
    )


async def _reserve(sessions: async_sessionmaker[AsyncSession], suffix: str, amount: str):
    return await PostgresLedger(sessions).reserve(
        tenant_id="tenant-test",
        period="monthly",
        request_id=f"req-{suffix}",
        attempt_id=f"att-{suffix}",
        amount=Decimal(amount),
        price_version=1,
    )


@pytest.mark.asyncio
async def test_concurrent_final_unit_reservations_cannot_overdraw(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await _attempt(sessions, "a")
    await _attempt(sessions, "b")
    ledger = PostgresLedger(sessions)

    results = await asyncio.gather(
        ledger.reserve(
            tenant_id="tenant-test",
            period="monthly",
            request_id="req-a",
            attempt_id="att-a",
            amount=Decimal("1.00"),
            price_version=1,
        ),
        ledger.reserve(
            tenant_id="tenant-test",
            period="monthly",
            request_id="req-b",
            attempt_id="att-b",
            amount=Decimal("1.00"),
            price_version=1,
        ),
        return_exceptions=True,
    )

    successes = [result for result in results if isinstance(result, Reservation)]
    failures = [result for result in results if isinstance(result, BudgetExceeded)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert successes[0].state == "held"
    async with sessions() as session:
        budget = await session.get(Budget, ("tenant-test", "monthly"))
        reservations = list((await session.scalars(select(ReservationRow))).all())
        assert budget is not None
        assert budget.available_usd == Decimal("0")
        assert len(reservations) == 1
        assert reservations[0].reserved_usd == Decimal("1.00")


@pytest.mark.asyncio
async def test_settlement_is_exactly_once_and_releases_only_unused_hold(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await _attempt(sessions, "settle")
    await _reserve(sessions, "settle", "0.40")
    ledger = PostgresLedger(sessions)

    first, second = await asyncio.gather(
        ledger.settle(
            attempt_id="att-settle", actual=Decimal("0.15"), input_tokens=10, output_tokens=5
        ),
        ledger.settle(
            attempt_id="att-settle", actual=Decimal("0.15"), input_tokens=10, output_tokens=5
        ),
    )

    assert first.state == second.state == "settled"
    assert first.settled_usd == second.settled_usd == Decimal("0.15")
    with pytest.raises(SettlementConflict):
        await ledger.settle(
            attempt_id="att-settle", actual=Decimal("0.16"), input_tokens=10, output_tokens=5
        )
    async with sessions() as session:
        budget = await session.get(Budget, ("tenant-test", "monthly"))
        reservation = await session.scalar(
            select(ReservationRow).where(ReservationRow.attempt_id == "att-settle")
        )
        attempt = await session.get(Attempt, "att-settle")
        assert budget is not None and reservation is not None and attempt is not None
        assert budget.available_usd == Decimal("0.85")
        assert reservation.state == "settled"
        assert reservation.settled_usd == Decimal("0.15")
        assert attempt.cost_usd == Decimal("0.15")
        assert (attempt.input_tokens, attempt.output_tokens) == (10, 5)


@pytest.mark.asyncio
async def test_void_releases_full_hold_exactly_once(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await _attempt(sessions, "void")
    await _reserve(sessions, "void", "0.40")
    ledger = PostgresLedger(sessions)

    first, second = await asyncio.gather(
        ledger.void(attempt_id="att-void", reason="pre_dispatch_failure"),
        ledger.void(attempt_id="att-void", reason="pre_dispatch_failure"),
    )

    assert first.state == second.state == "voided"
    assert first.settled_usd == second.settled_usd == Decimal("0")
    with pytest.raises(SettlementConflict):
        await ledger.void(attempt_id="att-void", reason="different_reason")
    with pytest.raises(SettlementConflict):
        await ledger.settle(attempt_id="att-void", actual=Decimal("0"))
    async with sessions() as session:
        budget = await session.get(Budget, ("tenant-test", "monthly"))
        reservation = await session.scalar(
            select(ReservationRow).where(ReservationRow.attempt_id == "att-void")
        )
        assert budget is not None and reservation is not None
        assert budget.available_usd == Decimal("1.00")
        assert reservation.state == "voided"
        assert reservation.settled_usd == Decimal("0")


@pytest.mark.asyncio
async def test_missing_usage_leaves_ambiguous_charge_held(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await _attempt(sessions, "held")
    await _reserve(sessions, "held", "0.40")
    store = PostgresStore(sessions)
    await store.record_attempt(
        attempt_id="att-held",
        request_id="req-held",
        ordinal=0,
        endpoint_id="endpoint-test",
        outcome="dispatched",
    )

    # Deliberately do not settle or void: usage is ambiguous after dispatch.
    async with sessions() as session:
        budget = await session.get(Budget, ("tenant-test", "monthly"))
        reservation = await session.scalar(
            select(ReservationRow).where(ReservationRow.attempt_id == "att-held")
        )
        attempt = await session.get(Attempt, "att-held")
        request = await session.get(Request, "req-held")
        assert budget is not None and reservation is not None and attempt is not None
        assert request is not None
        assert reservation.state == "held"
        assert reservation.settled_usd == Decimal("0")
        assert budget.available_usd == Decimal("0.60")
        assert attempt.cost_usd is None
        assert attempt.input_tokens is None
        assert attempt.output_tokens is None
