"""Real-Postgres P0/P1 tests for key lifecycle and operations aggregates."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import func, select
from test_api import (
    ADMIN_KEY,
    GENERATE_KEY,
    CountingAdapter,
    Harness,
    body,
    headers,
    make_harness,
    post_generate,
)

from gateway.models import (
    Attempt,
    AuditEvent,
    EventOutbox,
    GatewayKey,
    Tenant,
)
from gateway.models import Request as RequestRow
from gateway.models import Reservation as ReservationRow
from gateway.providers import SimulatorAdapter
from gateway.services.seed import CUSTOMER_TENANT_ID, GENERATE_KEY_ID, TENANT_ID

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a disposable Postgres database",
)

FIXED_TIME = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
UNKNOWN_KEY = "unknown-key-0123456789abcdef0123456789abcdef"


def request_row(
    request_id: str,
    tenant_id: str = TENANT_ID,
    *,
    cache_status: str = "miss",
    failure_code: str | None = None,
    created_at: datetime = FIXED_TIME,
) -> RequestRow:
    return RequestRow(
        id=request_id,
        tenant_id=tenant_id,
        policy_name="faq-public",
        policy_revision=1,
        task_type="faq",
        data_class="public",
        status="failed" if failure_code is not None else "succeeded",
        cache_status=cache_status,
        correlation_id=f"corr-{request_id}",
        trace_id=f"trace-{request_id}",
        decision_document={},
        failure_code=failure_code,
        created_at=created_at,
        updated_at=created_at,
        completed_at=created_at,
    )


def attempt_row(
    attempt_id: str,
    request_id: str,
    *,
    ordinal: int = 0,
    ttft_ms: int | None = None,
    latency_ms: int | None = None,
) -> Attempt:
    return Attempt(
        id=attempt_id,
        request_id=request_id,
        ordinal=ordinal,
        endpoint_id="low-cost-a",
        outcome="succeeded",
        ttft_ms=ttft_ms,
        latency_ms=latency_ms,
        input_tokens=1,
        output_tokens=1,
        cost_usd=Decimal("0.1"),
        created_at=FIXED_TIME,
        updated_at=FIXED_TIME,
    )


def reservation_row(
    attempt_id: str,
    request_id: str,
    *,
    state: str,
    reserved_usd: str,
    settled_usd: str = "0",
) -> ReservationRow:
    return ReservationRow(
        attempt_id=attempt_id,
        request_id=request_id,
        tenant_id=TENANT_ID,
        period="monthly",
        state=state,
        reserved_usd=Decimal(reserved_usd),
        settled_usd=Decimal(settled_usd),
        price_version=1,
        resolved_at=FIXED_TIME if state != "held" else None,
        void_reason="retry" if state == "voided" else None,
        created_at=FIXED_TIME,
        updated_at=FIXED_TIME,
    )


async def seed_two_tenant_requests(harness: Harness) -> None:
    async with harness.sessions.begin() as session:
        session.add_all(
            [
                request_row("req-owner", TENANT_ID, cache_status="hit"),
                request_row("req-customer", CUSTOMER_TENANT_ID, cache_status="miss"),
            ]
        )


async def assert_no_side_effects(harness: Harness, provider: CountingAdapter) -> None:
    assert provider.calls == 0
    async with harness.sessions() as session:
        for model in (RequestRow, Attempt, ReservationRow, EventOutbox, AuditEvent):
            count = await session.scalar(select(func.count()).select_from(model))
            assert count == 0, model.__tablename__


async def assert_no_audit_events(harness: Harness) -> None:
    async with harness.sessions() as session:
        count = await session.scalar(select(func.count()).select_from(AuditEvent))
        assert count == 0


@pytest.mark.asyncio
async def test_unknown_well_formed_key_is_unauthenticated_without_side_effects() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(), "unknown-key", token=UNKNOWN_KEY)

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"
        await assert_no_side_effects(harness, provider)


@pytest.mark.asyncio
async def test_disabled_key_is_unauthenticated_without_side_effects() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.sessions.begin() as session:
            key = await session.get(GatewayKey, GENERATE_KEY_ID)
            assert key is not None
            key.status = "disabled"

        async with harness.client() as client:
            response = await post_generate(client, body(), "disabled-key")

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"
        await assert_no_side_effects(harness, provider)


@pytest.mark.asyncio
async def test_expired_key_is_unauthenticated_without_side_effects() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.sessions.begin() as session:
            key = await session.get(GatewayKey, GENERATE_KEY_ID)
            assert key is not None
            key.expires_at = datetime.now(UTC) - timedelta(minutes=1)

        async with harness.client() as client:
            response = await post_generate(client, body(), "expired-key")

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"
        await assert_no_side_effects(harness, provider)


@pytest.mark.asyncio
async def test_inactive_tenant_is_unauthenticated_without_side_effects() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.sessions.begin() as session:
            tenant = await session.get(Tenant, TENANT_ID)
            assert tenant is not None
            tenant.status = "inactive"

        async with harness.client() as client:
            response = await post_generate(client, body(), "inactive-tenant")

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"
        await assert_no_side_effects(harness, provider)


@pytest.mark.asyncio
async def test_active_key_control_generates_without_audit_side_effects() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(first_token_ms=120_000), "active-control")

        assert response.status_code == 200, response.text
        assert provider.calls == 1
        await assert_no_audit_events(harness)


@pytest.mark.asyncio
async def test_future_expiry_key_control_generates_without_audit_side_effects() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.sessions.begin() as session:
            key = await session.get(GatewayKey, GENERATE_KEY_ID)
            assert key is not None
            key.expires_at = datetime.now(UTC) + timedelta(hours=1)

        async with harness.client() as client:
            response = await post_generate(
                client, body(first_token_ms=120_000), "future-expiry-control"
            )

        assert response.status_code == 200, response.text
        assert provider.calls == 1
        await assert_no_audit_events(harness)


@pytest.mark.asyncio
async def test_admin_scope_does_not_authorize_generate() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(), "admin-cannot-generate", token=ADMIN_KEY)

        assert response.status_code == 403
        assert response.json()["error"]["code"] == "policy_denied"
        await assert_no_side_effects(harness, provider)


@pytest.mark.asyncio
async def test_generate_scope_does_not_authorize_admin_policy_listing() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await client.get("/v1/policies", headers=headers(GENERATE_KEY))

        assert response.status_code == 403
        assert response.json()["error"]["code"] == "policy_denied"
        await assert_no_side_effects(harness, provider)


@pytest.mark.asyncio
async def test_owner_aggregates_are_restricted_to_own_tenant() -> None:
    async with make_harness() as harness:
        await seed_two_tenant_requests(harness)
        async with harness.client() as client:
            response = await client.get(
                "/v1/ops/aggregates",
                params={"period": "all"},
                headers=headers(GENERATE_KEY),
            )

        assert response.status_code == 200, response.text
        aggregates = response.json()["aggregates"]
        assert len(aggregates) == 1
        assert aggregates[0]["tenant_id"] == TENANT_ID
        assert aggregates[0]["requests"] == 1
        assert aggregates[0]["cache_hits"] == 1
        assert aggregates[0]["cache_misses"] == 0


@pytest.mark.asyncio
async def test_owner_aggregates_cross_tenant_filter_returns_404() -> None:
    async with make_harness() as harness:
        await seed_two_tenant_requests(harness)
        async with harness.client() as client:
            response = await client.get(
                "/v1/ops/aggregates",
                params={"period": "all", "tenant_id": CUSTOMER_TENANT_ID},
                headers=headers(GENERATE_KEY),
            )

        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
        await assert_no_audit_events(harness)


@pytest.mark.asyncio
async def test_admin_aggregates_include_all_tenants() -> None:
    async with make_harness() as harness:
        await seed_two_tenant_requests(harness)
        async with harness.client() as client:
            response = await client.get(
                "/v1/ops/aggregates",
                params={"period": "all"},
                headers=headers(ADMIN_KEY),
            )

        assert response.status_code == 200, response.text
        aggregates = response.json()["aggregates"]
        assert len(aggregates) == 2
        assert {item["tenant_id"] for item in aggregates} == {
            TENANT_ID,
            CUSTOMER_TENANT_ID,
        }
        assert all(item["requests"] == 1 for item in aggregates)


@pytest.mark.asyncio
async def test_admin_aggregates_filter_to_requested_tenant() -> None:
    async with make_harness() as harness:
        await seed_two_tenant_requests(harness)
        async with harness.client() as client:
            response = await client.get(
                "/v1/ops/aggregates",
                params={"period": "all", "tenant_id": CUSTOMER_TENANT_ID},
                headers=headers(ADMIN_KEY),
            )

        assert response.status_code == 200, response.text
        aggregates = response.json()["aggregates"]
        assert len(aggregates) == 1
        assert aggregates[0]["tenant_id"] == CUSTOMER_TENANT_ID
        assert aggregates[0]["requests"] == 1
        assert aggregates[0]["cache_hits"] == 0
        assert aggregates[0]["cache_misses"] == 1


@pytest.mark.asyncio
async def test_aggregates_reject_invalid_period() -> None:
    async with make_harness() as harness:
        async with harness.client() as client:
            response = await client.get(
                "/v1/ops/aggregates",
                params={"period": "weekly"},
                headers=headers(ADMIN_KEY),
            )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request"
        assert response.json()["error"]["message"] == "period must be monthly or all"
        await assert_no_audit_events(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [GENERATE_KEY, ADMIN_KEY], ids=["owner", "admin"])
async def test_aggregates_are_empty_when_no_requests_are_stored(key: str) -> None:
    async with make_harness() as harness:
        async with harness.client() as client:
            response = await client.get(
                "/v1/ops/aggregates",
                params={"period": "all"},
                headers=headers(key),
            )

        assert response.status_code == 200, response.text
        assert response.json() == {"aggregates": []}


@pytest.mark.asyncio
async def test_aggregates_calculate_request_error_cache_spend_and_latency_from_rows() -> None:
    async with make_harness() as harness:
        async with harness.sessions.begin() as session:
            session.add_all(
                [
                    request_row("req-hit", cache_status="hit"),
                    request_row(
                        "req-miss",
                        cache_status="miss",
                        failure_code="provider_error",
                    ),
                    request_row("req-bypass", cache_status="bypassed"),
                    request_row(
                        "req-not-attempted",
                        cache_status="not_attempted",
                        failure_code="budget_exceeded",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    attempt_row(
                        "attempt-voided",
                        "req-hit",
                        ordinal=0,
                        ttft_ms=100,
                        latency_ms=1000,
                    ),
                    attempt_row(
                        "attempt-settled",
                        "req-hit",
                        ordinal=1,
                        ttft_ms=200,
                        latency_ms=2000,
                    ),
                    attempt_row(
                        "attempt-miss",
                        "req-miss",
                        ttft_ms=300,
                        latency_ms=3000,
                    ),
                    attempt_row("attempt-held", "req-bypass", latency_ms=4000),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    reservation_row(
                        "attempt-voided",
                        "req-hit",
                        state="voided",
                        reserved_usd="9",
                    ),
                    reservation_row(
                        "attempt-settled",
                        "req-hit",
                        state="settled",
                        reserved_usd="1",
                        settled_usd="0.25",
                    ),
                    reservation_row(
                        "attempt-miss",
                        "req-miss",
                        state="settled",
                        reserved_usd="0.5",
                        settled_usd="0.125",
                    ),
                    reservation_row(
                        "attempt-held",
                        "req-bypass",
                        state="held",
                        reserved_usd="0.75",
                    ),
                ]
            )

        async with harness.client() as client:
            response = await client.get(
                "/v1/ops/aggregates",
                params={"period": "all"},
                headers=headers(GENERATE_KEY),
            )

        assert response.status_code == 200, response.text
        aggregates = response.json()["aggregates"]
        assert len(aggregates) == 1
        aggregate = aggregates[0]
        assert aggregate["tenant_id"] == TENANT_ID
        assert aggregate["period"] == "all"
        assert aggregate["requests"] == 4
        assert aggregate["errors"] == 2
        assert aggregate["cache_hits"] == 1
        assert aggregate["cache_misses"] == 1
        assert aggregate["cache_bypassed"] == 1
        assert aggregate["cache_not_attempted"] == 1
        assert Decimal(aggregate["spend_usd"]) == Decimal("0.375")
        assert Decimal(aggregate["held_usd"]) == Decimal("0.75")
        assert aggregate["ttft_avg_ms"] == 200
        assert aggregate["p50_ttft_ms"] == 200
        assert aggregate["p95_ttft_ms"] == 300
        assert aggregate["latency_avg_ms"] == 2500
        assert aggregate["p50_latency_ms"] == 2000
        assert aggregate["p95_latency_ms"] == 4000


@pytest.mark.asyncio
async def test_monthly_aggregates_exclude_prior_month_while_all_includes_it() -> None:
    async with make_harness() as harness:
        async with harness.sessions.begin() as session:
            session.add_all(
                [
                    request_row(
                        "req-current",
                        cache_status="hit",
                        created_at=datetime(2026, 1, 15, tzinfo=UTC),
                    ),
                    request_row(
                        "req-prior",
                        cache_status="miss",
                        created_at=datetime(2025, 12, 15, tzinfo=UTC),
                    ),
                ]
            )

        with patch("gateway.services.gateway.datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 20, tzinfo=UTC)
            async with harness.client() as client:
                monthly = await client.get(
                    "/v1/ops/aggregates",
                    params={"period": "monthly"},
                    headers=headers(GENERATE_KEY),
                )
                all_time = await client.get(
                    "/v1/ops/aggregates",
                    params={"period": "all"},
                    headers=headers(GENERATE_KEY),
                )

        assert monthly.status_code == 200, monthly.text
        assert all_time.status_code == 200, all_time.text
        monthly_aggregate = monthly.json()["aggregates"][0]
        assert monthly_aggregate["period"] == "monthly"
        assert monthly_aggregate["requests"] == 1
        assert monthly_aggregate["cache_hits"] == 1
        assert monthly_aggregate["cache_misses"] == 0
        all_aggregate = all_time.json()["aggregates"][0]
        assert all_aggregate["period"] == "all"
        assert all_aggregate["requests"] == 2
        assert all_aggregate["cache_hits"] == 1
        assert all_aggregate["cache_misses"] == 1
