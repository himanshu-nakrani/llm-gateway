"""P0 fault windows between ledger commits and attempt/outbox persistence.

These tests intentionally require the assigned disposable Postgres database.
They describe the required accounting behavior; a failure is a product bug to
report, not an expectation to weaken.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest
from test_api import CountingAdapter, body, make_harness, post_generate

from gateway.models import Budget
from gateway.providers import SimulatorAdapter

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to the disposable persistence-fault database",
)


class FaultStore:
    """Fail one selected write before delegating; all other store calls are real."""

    def __init__(
        self,
        delegate: Any,
        *,
        outcome: str | None = None,
        event_type: str | None = None,
    ) -> None:
        self.delegate = delegate
        self.outcome = outcome
        self.event_type = event_type
        self.fired = False

    def _fail(self, candidate: str | None, expected: str | None) -> None:
        if not self.fired and expected is not None and candidate == expected:
            self.fired = True
            raise RuntimeError(f"injected persistence failure: {expected}")

    async def record_attempt(self, **kwargs: Any) -> Any:
        self._fail(kwargs.get("outcome"), self.outcome)
        return await self.delegate.record_attempt(**kwargs)

    async def append_event(self, **kwargs: Any) -> Any:
        self._fail(kwargs.get("event_type"), self.event_type)
        return await self.delegate.append_event(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.delegate, name)


async def exercise_fault(
    *,
    outcome: str | None = None,
    event_type: str | None = None,
) -> dict[str, Any]:
    """Run one real generation with one injected repository failure."""

    assert TEST_DATABASE_URL is not None
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        store = harness.store
        harness.service.store = FaultStore(
            store,
            outcome=outcome,
            event_type=event_type,
        )
        async with harness.sessions() as session:
            budget = await session.get(Budget, ("tenant-dev", "monthly"))
            assert budget is not None
            initial_available = budget.available_usd

        key = f"persistence-{outcome or event_type}"
        transport = httpx.ASGITransport(
            app=harness.app,
            raise_app_exceptions=False,
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            response = await post_generate(client, body(), key)

        row = await store.get_request_by_idempotency("tenant-dev", key)
        assert row is not None
        assert len(row.attempts) == 1
        attempt = row.attempts[0]
        reservation = attempt.reservation
        assert reservation is not None
        async with harness.sessions() as session:
            budget = await session.get(Budget, ("tenant-dev", "monthly"))
            assert budget is not None
            available = budget.available_usd

        return {
            "status_code": response.status_code,
            "response_text": response.text,
            "provider_calls": provider.calls,
            "request_status": row.status,
            "attempt_outcome": attempt.outcome,
            "reservation_state": reservation.state,
            "input_tokens": attempt.input_tokens,
            "output_tokens": attempt.output_tokens,
            "initial_available": initial_available,
            "available": available,
        }


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-001: pre-dispatch persistence failures leave unused reservations held",
    strict=True,
)
@pytest.mark.parametrize(
    ("outcome", "event_type"),
    [("dispatched", None), (None, "attempt.reserved")],
)
async def test_pre_dispatch_persistence_failure_releases_unused_hold(
    outcome: str | None,
    event_type: str | None,
) -> None:
    # Arrange: a real reservation followed by one failed pre-provider write.
    result = await exercise_fault(outcome=outcome, event_type=event_type)

    # Assert: no provider work means no charge may remain held or pending.
    assert result["provider_calls"] == 0
    assert result["reservation_state"] == "voided", result
    assert result["attempt_outcome"] not in {"pending", "reserved", "dispatched"}, result
    assert result["request_status"] not in {"pending", "running"}, result
    assert result["available"] == result["initial_available"], result
    assert result["status_code"] == 503, result


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-002: post-settlement persistence failures contradict committed terminal usage",
    strict=True,
)
@pytest.mark.parametrize(
    ("outcome", "event_type"),
    [("succeeded", None), (None, "attempt.completed")],
)
async def test_post_settlement_persistence_failure_preserves_committed_usage(
    outcome: str | None,
    event_type: str | None,
) -> None:
    # Arrange: the provider and ledger settlement complete before one write fails.
    result = await exercise_fault(outcome=outcome, event_type=event_type)

    # Assert: later persistence errors cannot erase or contradict settled usage.
    assert result["provider_calls"] == 1
    assert result["reservation_state"] == "settled", result
    assert result["input_tokens"] is not None, result
    assert result["output_tokens"] is not None, result
    assert result["attempt_outcome"] in {"succeeded", "reconciliation_required"}, result
    assert result["request_status"] in {"succeeded", "reconciliation_required"}, result
    assert result["status_code"] != 500, result
