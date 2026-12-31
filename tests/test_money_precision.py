"""Postgres money precision, validation, and conservation tests.

Only the assigned disposable database is used.  Every test (including every
parametrized case) drops and recreates the project's tables.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.contracts import DataClass, PolicyDocument, Reservation
from gateway.db import create_engine, create_session_factory
from gateway.models import (
    Attempt,
    Base,
    Budget,
    Endpoint,
    RoutePolicy,
    Tenant,
)
from gateway.models import Reservation as ReservationRow
from gateway.services.ledger import PostgresLedger
from gateway.services.postgres import PostgresStore

DISPOSABLE_DATABASE_PREFIX = "llm_gateway_test"
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
LIMIT = Decimal("1.000000000000000000")
EXACT_RESERVATION = Decimal("0.123456789012345678")
EXACT_SETTLEMENT = Decimal("0.000000000000000001")
HALF_QUANTUM_RESERVATION = Decimal("0.0000000000000000015")
HALF_QUANTUM_SETTLEMENT = Decimal("0.0000000000000000005")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to the assigned disposable Postgres database",
)


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    database = make_url(TEST_DATABASE_URL).database if TEST_DATABASE_URL else None
    if not database or not database.startswith(DISPOSABLE_DATABASE_PREFIX):
        pytest.fail(f"refusing to run money tests against {TEST_DATABASE_URL!r}")
    engine = create_engine(TEST_DATABASE_URL)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    async with factory.begin() as session:
        session.add(Tenant(id="tenant-test", name="Money test tenant", status="active"))
        session.add(
            RoutePolicy(
                name="policy-test",
                revision=1,
                document=PolicyDocument(eligible_endpoints=["endpoint-test"]).model_dump(
                    mode="json"
                ),
                cohort_percent=100,
                is_current=True,
                created_by="money-precision-test",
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
                limit_usd=LIMIT,
                available_usd=LIMIT,
            )
        )
    try:
        yield factory
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


async def _create_attempt(sessions: async_sessionmaker[AsyncSession]) -> None:
    store = PostgresStore(sessions)
    await store.get_or_create_request(
        request_id="req-money",
        tenant_id="tenant-test",
        policy_name="policy-test",
        policy_revision=1,
        task_type="general",
        data_class=DataClass.PUBLIC,
        idempotency_key=None,
        request_hash=None,
        correlation_id="corr-money",
    )
    await store.record_attempt(
        attempt_id="att-money",
        request_id="req-money",
        ordinal=0,
        endpoint_id="endpoint-test",
    )


async def _reserve(sessions: async_sessionmaker[AsyncSession], amount: Any) -> Reservation:
    return await PostgresLedger(sessions).reserve(
        tenant_id="tenant-test",
        period="monthly",
        request_id="req-money",
        attempt_id="att-money",
        amount=amount,
        price_version=1,
    )


async def _load_rows(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[Budget, ReservationRow | None, Attempt]:
    async with sessions() as session:
        budget = await session.get(Budget, ("tenant-test", "monthly"))
        reservation = await session.scalar(
            select(ReservationRow).where(ReservationRow.attempt_id == "att-money")
        )
        attempt = await session.get(Attempt, "att-money")
    assert budget is not None
    assert attempt is not None
    return budget, reservation, attempt


def _contract_values(value: Reservation | ReservationRow) -> tuple[Any, ...]:
    period = value.budget_period if isinstance(value, Reservation) else value.period
    return (
        value.attempt_id,
        value.state,
        value.reserved_usd,
        value.settled_usd,
        value.price_version,
        period,
    )


def _accounting_total(
    budget: Budget, reservation: ReservationRow | None
) -> tuple[Decimal, Decimal, Decimal]:
    held = (
        reservation.reserved_usd
        if reservation is not None and reservation.state == "held"
        else Decimal(0)
    )
    settled = (
        reservation.settled_usd
        if reservation is not None and reservation.state == "settled"
        else Decimal(0)
    )
    return budget.available_usd + held + settled, held, settled


def _assert_conservation(
    budget: Budget, reservation: ReservationRow | None, *, limit: Decimal = LIMIT
) -> None:
    total, held, settled = _accounting_total(budget, reservation)
    row = None if reservation is None else _contract_values(reservation)
    assert (budget.limit_usd, total) == (limit, limit), (
        "expected the original limit and available + held + settled to be equal\n"
        f"expected limit/total: {limit} / {limit}\n"
        f"actual limit/total:   {budget.limit_usd} / {total}\n"
        f"available={budget.available_usd}; held={held}; settled={settled}\n"
        f"reservation row={row}"
    )


def _assert_contract_and_conservation(
    returned: Reservation,
    budget: Budget,
    row: ReservationRow,
    *,
    limit: Decimal = LIMIT,
) -> None:
    expected_contract = _contract_values(row)
    actual_contract = _contract_values(returned)
    total, held, settled = _accounting_total(budget, row)
    assert actual_contract == expected_contract and budget.limit_usd == limit and total == limit, (
        "expected the returned contract to equal the reloaded row and "
        "available + held + settled to conserve the original limit\n"
        f"expected contract (reloaded row): {expected_contract}\n"
        f"actual contract (returned):       {actual_contract}\n"
        f"expected limit/total: {limit} / {limit}\n"
        f"actual limit/total:   {budget.limit_usd} / {total}\n"
        f"available={budget.available_usd}; held={held}; settled={settled}"
    )


@pytest.mark.asyncio
async def test_exact_18_digit_reserve_and_settle_match_rows_and_conserve_limit(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    # Arrange
    await _create_attempt(sessions)
    ledger = PostgresLedger(sessions)

    # Act: reserve an exact 18-fractional-digit amount.
    reserved = await _reserve(sessions, EXACT_RESERVATION)

    # Assert: the receipt, stored row, and accounting agree after reservation.
    budget, row, attempt = await _load_rows(sessions)
    assert row is not None
    _assert_contract_and_conservation(reserved, budget, row)
    assert (row.state, row.reserved_usd, row.settled_usd) == (
        "held",
        EXACT_RESERVATION,
        Decimal(0),
    )
    assert attempt.cost_usd is None

    # Act: settle an exact 18-fractional-digit actual charge.
    settled = await ledger.settle(
        attempt_id="att-money",
        actual=EXACT_SETTLEMENT,
        input_tokens=7,
        output_tokens=3,
    )

    # Assert: the receipt, stored rows, and accounting agree after settlement.
    budget, row, attempt = await _load_rows(sessions)
    assert row is not None
    _assert_contract_and_conservation(settled, budget, row)
    assert (row.state, row.reserved_usd, row.settled_usd) == (
        "settled",
        EXACT_RESERVATION,
        EXACT_SETTLEMENT,
    )
    assert (attempt.cost_usd, attempt.input_tokens, attempt.output_tokens) == (
        EXACT_SETTLEMENT,
        7,
        3,
    )


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-006: half-quantum reserve rounding breaks receipt equality and conservation",
    strict=True,
)
async def test_half_quantum_reserve_matches_reloaded_row_and_conserves_limit(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    # Arrange
    await _create_attempt(sessions)

    # Act
    returned = await _reserve(sessions, HALF_QUANTUM_RESERVATION)

    # Assert
    budget, row, _attempt = await _load_rows(sessions)
    assert row is not None
    _assert_contract_and_conservation(returned, budget, row)


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-006: half-quantum settlement rounding breaks receipt equality and conservation",
    strict=True,
)
async def test_half_quantum_settlement_matches_reloaded_row_and_conserves_limit(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    # Arrange: an exact hold isolates settlement rounding from reservation rounding.
    await _create_attempt(sessions)
    ledger = PostgresLedger(sessions)
    exact_hold = Decimal("0.000000000000000002")
    reserved = await _reserve(sessions, exact_hold)
    budget, row, _attempt = await _load_rows(sessions)
    assert row is not None
    _assert_contract_and_conservation(reserved, budget, row)

    # Act
    settled = await ledger.settle(
        attempt_id="att-money",
        actual=HALF_QUANTUM_SETTLEMENT,
        input_tokens=1,
        output_tokens=1,
    )

    # Assert
    budget, row, attempt = await _load_rows(sessions)
    assert row is not None
    _assert_contract_and_conservation(settled, budget, row)
    assert attempt.cost_usd == row.settled_usd


INVALID_AMOUNTS = [
    pytest.param(True, TypeError, id="bool"),
    pytest.param(1.0, TypeError, id="float"),
    pytest.param(Decimal("NaN"), ValueError, id="nan"),
    pytest.param(Decimal("Infinity"), ValueError, id="positive-infinity"),
    pytest.param(Decimal("-Infinity"), ValueError, id="negative-infinity"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("amount", "error_type"), INVALID_AMOUNTS)
async def test_reserve_rejects_invalid_amounts_without_mutating_accounting(
    sessions: async_sessionmaker[AsyncSession],
    amount: Any,
    error_type: type[Exception],
) -> None:
    # Arrange
    await _create_attempt(sessions)

    # Act / Assert
    with pytest.raises(error_type):
        await _reserve(sessions, amount)
    budget, row, attempt = await _load_rows(sessions)
    assert row is None
    assert attempt.outcome == "pending"
    _assert_conservation(budget, row)


@pytest.mark.asyncio
@pytest.mark.parametrize(("amount", "error_type"), INVALID_AMOUNTS)
async def test_settle_rejects_invalid_amounts_without_mutating_accounting(
    sessions: async_sessionmaker[AsyncSession],
    amount: Any,
    error_type: type[Exception],
) -> None:
    # Arrange
    await _create_attempt(sessions)
    await _reserve(sessions, EXACT_RESERVATION)
    ledger = PostgresLedger(sessions)

    # Act / Assert
    with pytest.raises(error_type):
        await ledger.settle(attempt_id="att-money", actual=amount)
    budget, row, attempt = await _load_rows(sessions)
    assert row is not None
    assert (row.state, row.settled_usd) == ("held", Decimal(0))
    assert attempt.cost_usd is None
    _assert_conservation(budget, row)


INVALID_TOKEN_COUNTS = [
    pytest.param(True, id="bool"),
    pytest.param(1.0, id="float"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="positive-infinity"),
    pytest.param(float("-inf"), id="negative-infinity"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
@pytest.mark.parametrize("value", INVALID_TOKEN_COUNTS)
async def test_settle_rejects_invalid_token_counts_without_mutating_accounting(
    sessions: async_sessionmaker[AsyncSession],
    field: str,
    value: Any,
) -> None:
    # Arrange
    await _create_attempt(sessions)
    await _reserve(sessions, EXACT_RESERVATION)
    ledger = PostgresLedger(sessions)

    # Act / Assert
    with pytest.raises(ValueError):
        await ledger.settle(
            attempt_id="att-money",
            actual=EXACT_SETTLEMENT,
            **{field: value},
        )
    budget, row, attempt = await _load_rows(sessions)
    assert row is not None
    assert (row.state, row.settled_usd) == ("held", Decimal(0))
    assert (attempt.cost_usd, attempt.input_tokens, attempt.output_tokens) == (None, None, None)
    _assert_conservation(budget, row)
