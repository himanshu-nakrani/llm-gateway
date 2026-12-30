"""Transactional Postgres budget ledger.

Expected call ordering is: create the request, record its attempt with outcome
``pending``, call :meth:`PostgresLedger.reserve`, and only then dispatch to a
provider.  Call ``settle`` when actual usage is known, ``void`` for a known
zero-charge outcome, or neither when usage is ambiguous; the latter deliberately
leaves the reservation ``held``.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from gateway.contracts import (
    BudgetExceeded,
    BudgetStoreUnavailable,
    Reservation,
    ReservationNotFound,
)
from gateway.db import SessionFactory, session_factory_for
from gateway.models import Attempt, Budget, Request, Reservation as ReservationRow, utcnow


class SettlementConflict(ValueError):
    """A reservation was already resolved differently or settlement is invalid."""


def _money(value: Decimal, *, name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal, never float")
    if not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a finite, non-negative Decimal")
    return value


def _tokens(value: int | None, *, name: str) -> None:
    if value is not None and (
        isinstance(value, bool) or not isinstance(value, int) or value < 0
    ):
        raise ValueError(f"{name} must be a non-negative integer or None")


def _contract(row: ReservationRow) -> Reservation:
    return Reservation(
        attempt_id=row.attempt_id,
        state=row.state,
        reserved_usd=row.reserved_usd,
        settled_usd=row.settled_usd,
        price_version=row.price_version,
        budget_period=row.period,
    )


class PostgresLedger:
    """Implementation of the fixed :class:`gateway.contracts.Ledger` protocol."""

    def __init__(self, bind: AsyncEngine | SessionFactory) -> None:
        self._sessions = session_factory_for(bind)

    async def reserve(
        self,
        *,
        tenant_id: str,
        period: str,
        request_id: str,
        attempt_id: str,
        amount: Decimal,
        price_version: int,
    ) -> Reservation:
        amount = _money(amount, name="amount")
        if isinstance(price_version, bool) or not isinstance(price_version, int) or price_version < 1:
            raise ValueError("price_version must be a positive integer")

        try:
            async with self._sessions.begin() as session:
                # The attempt lock serializes retries for one attempt.  The budget
                # lock then serializes all final-unit reservations for that budget.
                attempt = await session.scalar(
                    select(Attempt).where(Attempt.id == attempt_id).with_for_update()
                )
                if attempt is None or attempt.request_id != request_id:
                    raise ReservationNotFound(f"attempt {attempt_id!r} was not found")
                request_tenant = await session.scalar(
                    select(Request.tenant_id).where(Request.id == request_id)
                )
                if request_tenant != tenant_id:
                    raise ReservationNotFound(f"attempt {attempt_id!r} was not found")

                existing = await session.scalar(
                    select(ReservationRow).where(ReservationRow.attempt_id == attempt_id)
                )
                if existing is not None:
                    if (
                        existing.tenant_id != tenant_id
                        or existing.period != period
                        or existing.request_id != request_id
                        or existing.reserved_usd != amount
                        or existing.price_version != price_version
                    ):
                        raise SettlementConflict(
                            "attempt already has a reservation with different terms"
                        )
                    return _contract(existing)

                budget = await session.scalar(
                    select(Budget)
                    .where(Budget.tenant_id == tenant_id, Budget.period == period)
                    .with_for_update()
                )
                if budget is None or budget.available_usd < amount:
                    raise BudgetExceeded("insufficient available budget")

                reservation = ReservationRow(
                    attempt_id=attempt_id,
                    request_id=request_id,
                    tenant_id=tenant_id,
                    period=period,
                    state="held",
                    reserved_usd=amount,
                    settled_usd=Decimal(0),
                    price_version=price_version,
                )
                budget.available_usd = budget.available_usd - amount
                if attempt.outcome == "pending":
                    attempt.outcome = "reserved"
                session.add(reservation)
                await session.flush()
                return _contract(reservation)
        except (BudgetExceeded, ReservationNotFound, SettlementConflict):
            raise
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            raise BudgetStoreUnavailable("budget store unavailable") from exc

    async def settle(
        self,
        *,
        attempt_id: str,
        actual: Decimal,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> Reservation:
        actual = _money(actual, name="actual")
        _tokens(input_tokens, name="input_tokens")
        _tokens(output_tokens, name="output_tokens")

        try:
            async with self._sessions.begin() as session:
                attempt, reservation = await self._lock_resolution_rows(session, attempt_id)
                if reservation.state == "settled":
                    self._check_settlement_retry(attempt, reservation, actual, input_tokens, output_tokens)
                    return _contract(reservation)
                if reservation.state == "voided":
                    raise SettlementConflict("a voided reservation cannot be settled")
                if actual > reservation.reserved_usd:
                    raise SettlementConflict("actual charge exceeds the reserved amount")
                self._check_attempt_usage(attempt, actual, input_tokens, output_tokens)

                budget = await self._lock_budget(session, reservation)
                unused = reservation.reserved_usd - actual
                released = budget.available_usd + unused
                if released > budget.limit_usd:
                    raise SettlementConflict("settlement would release more than the current hold")

                budget.available_usd = released
                reservation.state = "settled"
                reservation.settled_usd = actual
                reservation.resolved_at = utcnow()
                attempt.cost_usd = actual
                if input_tokens is not None:
                    attempt.input_tokens = input_tokens
                if output_tokens is not None:
                    attempt.output_tokens = output_tokens
                await session.flush()
                return _contract(reservation)
        except (ReservationNotFound, SettlementConflict):
            raise
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            raise BudgetStoreUnavailable("budget store unavailable") from exc

    async def void(self, *, attempt_id: str, reason: str) -> Reservation:
        try:
            async with self._sessions.begin() as session:
                _attempt, reservation = await self._lock_resolution_rows(session, attempt_id)
                if reservation.state == "voided":
                    if reservation.void_reason != reason:
                        raise SettlementConflict("reservation was voided for a different reason")
                    return _contract(reservation)
                if reservation.state == "settled":
                    raise SettlementConflict("a settled reservation cannot be voided")

                budget = await self._lock_budget(session, reservation)
                released = budget.available_usd + reservation.reserved_usd
                if released > budget.limit_usd:
                    raise SettlementConflict("void would release more than the current hold")

                budget.available_usd = released
                reservation.state = "voided"
                reservation.settled_usd = Decimal(0)
                reservation.void_reason = reason
                reservation.resolved_at = utcnow()
                await session.flush()
                return _contract(reservation)
        except (ReservationNotFound, SettlementConflict):
            raise
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            raise BudgetStoreUnavailable("budget store unavailable") from exc

    @staticmethod
    async def _lock_resolution_rows(
        session: AsyncSession, attempt_id: str
    ) -> tuple[Attempt, ReservationRow]:
        # Keep the same attempt -> reservation -> budget order in every writer.
        attempt = await session.scalar(
            select(Attempt).where(Attempt.id == attempt_id).with_for_update()
        )
        if attempt is None:
            raise ReservationNotFound(f"attempt {attempt_id!r} was not found")
        reservation = await session.scalar(
            select(ReservationRow)
            .where(ReservationRow.attempt_id == attempt_id)
            .with_for_update()
        )
        if reservation is None:
            raise ReservationNotFound(f"reservation for attempt {attempt_id!r} was not found")
        return attempt, reservation

    @staticmethod
    async def _lock_budget(session: AsyncSession, reservation: ReservationRow) -> Budget:
        budget = await session.scalar(
            select(Budget)
            .where(
                Budget.tenant_id == reservation.tenant_id,
                Budget.period == reservation.period,
            )
            .with_for_update()
        )
        if budget is None:
            raise BudgetStoreUnavailable("budget row is missing")
        return budget

    @staticmethod
    def _check_attempt_usage(
        attempt: Attempt,
        actual: Decimal,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> None:
        if attempt.cost_usd is not None and attempt.cost_usd != actual:
            raise SettlementConflict("attempt already records a different cost")
        if (
            input_tokens is not None
            and attempt.input_tokens is not None
            and attempt.input_tokens != input_tokens
        ):
            raise SettlementConflict("attempt already records different input usage")
        if (
            output_tokens is not None
            and attempt.output_tokens is not None
            and attempt.output_tokens != output_tokens
        ):
            raise SettlementConflict("attempt already records different output usage")

    @classmethod
    def _check_settlement_retry(
        cls,
        attempt: Attempt,
        reservation: ReservationRow,
        actual: Decimal,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> None:
        if reservation.settled_usd != actual:
            raise SettlementConflict("reservation was already settled for a different amount")
        cls._check_attempt_usage(attempt, actual, input_tokens, output_tokens)


__all__ = ["PostgresLedger", "SettlementConflict"]
