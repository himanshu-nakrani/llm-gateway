"""Postgres-backed HTTP acceptance tests for the MVP's critical invariants."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, AsyncIterator
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from gateway.api.main import create_app
from gateway.config import Settings
from gateway.contracts import BudgetStoreUnavailable, GenerateRequest, ProviderChunk, Usage
from gateway.db import create_engine, create_session_factory
from gateway.models import AuditEvent, Base, Budget, GatewayKey, Tenant
from gateway.providers import HTTPProviderAdapter, SimulatorAdapter, SimulatorScenario
from gateway.security import hash_gateway_key
from gateway.services.cache import InMemoryCacheStore
from gateway.services.gateway import DatabaseAuthenticator, GatewayService
from gateway.services.health import HealthDecision, InMemoryHealthStore
from gateway.services.ledger import PostgresLedger
from gateway.services.postgres import PostgresStore, policy_cohort_bucket
from gateway.services.seed import seed_database


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a disposable Postgres database",
)
GENERATE_KEY = "test-generate-key-0123456789abcdef0123456789abcdef"
ADMIN_KEY = "test-admin-key-0123456789abcdef0123456789abcdef"
OTHER_KEY = "test-other-key-0123456789abcdef0123456789abcdef"


class CountingAdapter:
    def __init__(self, delegate: Any) -> None:
        self.delegate = delegate
        self.calls = 0

    async def generate(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        self.calls += 1
        return await self.delegate.generate(endpoint, request, timeout_ms)

    def stream(self, endpoint: Any, request: Any, timeout_ms: int) -> AsyncIterator[Any]:
        self.calls += 1
        return self.delegate.stream(endpoint, request, timeout_ms)


@dataclass
class Harness:
    engine: Any
    sessions: Any
    store: PostgresStore
    service: GatewayService
    app: Any
    provider: Any

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )


@asynccontextmanager
async def make_harness(
    scenarios: dict[str, SimulatorScenario] | None = None,
    *,
    provider: Any | None = None,
    cache: Any | None = None,
    ledger: Any | None = None,
    health: Any | None = None,
    settings_overrides: dict[str, Any] | None = None,
) -> AsyncIterator[Harness]:
    assert TEST_DATABASE_URL is not None
    engine = create_engine(TEST_DATABASE_URL)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    sessions = create_session_factory(engine)
    with patch.dict(
        os.environ,
        {"GATEWAY_GENERATE_KEY": GENERATE_KEY, "GATEWAY_ADMIN_KEY": ADMIN_KEY},
    ):
        await seed_database(sessions)
    store = PostgresStore(sessions)
    settings = Settings(
        database_url=TEST_DATABASE_URL,
        quota_enabled=False,
        auto_migrate=False,
        seed_demo_data=False,
        simulator_enabled=True,
        **(settings_overrides or {}),
    )
    provider = provider or SimulatorAdapter(scenarios or {})
    service = GatewayService(
        store=store,
        ledger=ledger or PostgresLedger(sessions),
        cache=cache or InMemoryCacheStore(),
        provider=provider,
        settings=settings,
        health=health or InMemoryHealthStore(),
        quota=None,
        sessions=sessions,
    )
    app = create_app(service, DatabaseAuthenticator(store))
    try:
        yield Harness(engine, sessions, store, service, app, provider)
    finally:
        await engine.dispose()


def body(**overrides: Any) -> dict[str, Any]:
    value = {
        "policy": "faq-public",
        "input": "How do I reset my password?",
        "max_output_tokens": 32,
        # Generous headroom for real-Postgres setup on slow/coverage runs.
        # Deadline-specific tests always override this with an explicit budget.
        "first_token_ms": 30_000,
        "stream": False,
        "data_class_hint": "public",
    }
    value.update(overrides)
    return value


def headers(key: str = GENERATE_KEY, idempotency_key: str | None = None) -> dict[str, str]:
    result = {"Authorization": f"Bearer {key}"}
    if idempotency_key is not None:
        result["Idempotency-Key"] = idempotency_key
    return result


async def post_generate(
    client: httpx.AsyncClient,
    payload: dict[str, Any],
    key: str,
    token: str = GENERATE_KEY,
) -> httpx.Response:
    return await client.post(
        "/v1/generate", json=payload, headers=headers(token, key)
    )


def sse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    result = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        name = "message"
        data = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                data += line.removeprefix("data:").lstrip()
        result.append((name, json.loads(data)))
    return result


async def add_other_tenant(harness: Harness) -> None:
    async with harness.sessions.begin() as session:
        session.add(
            Tenant(
                id="tenant-other",
                name="Other tenant",
                status="active",
                default_data_class="public",
                access_scope="default",
                quota_per_minute=60,
                logging_enabled=False,
            )
        )
        session.add(
            GatewayKey(
                id="key-other",
                tenant_id="tenant-other",
                name="Other generate key",
                key_hash=hash_gateway_key(OTHER_KEY),
                scopes=["generate"],
                status="active",
            )
        )
        session.add(
            Budget(
                tenant_id="tenant-other",
                period="monthly",
                limit_usd=Decimal("10"),
                available_usd=Decimal("10"),
            )
        )


@pytest_asyncio.fixture
async def harness() -> AsyncIterator[Harness]:
    async with make_harness() as value:
        yield value


@pytest.mark.asyncio
async def test_idempotency_replay_and_owner_isolation(harness: Harness) -> None:
    await add_other_tenant(harness)
    async with harness.client() as client:
        first = await post_generate(client, body(), "same-key")
        assert first.status_code == 200, first.text
        replay = await post_generate(client, body(), "same-key")
        assert replay.status_code == 200
        assert replay.json()["request_id"] == first.json()["request_id"]
        assert replay.json()["output"] == first.json()["output"]
        conflict = await post_generate(client, body(input="different"), "same-key")
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
        request_id = first.json()["request_id"]
        other = await client.get(f"/v1/requests/{request_id}", headers=headers(OTHER_KEY))
        assert other.status_code == 404
        inspected = await client.get(f"/v1/requests/{request_id}", headers=headers())
        assert inspected.status_code == 200
        assert len(inspected.json()["attempts"]) == 1
    async with harness.sessions() as session:
        from gateway.models import Attempt, Request, Reservation

        assert len((await session.scalars(select(Request))).all()) == 1
        assert len((await session.scalars(select(Attempt))).all()) == 1
        assert len((await session.scalars(select(Reservation))).all()) == 1


@pytest.mark.asyncio
async def test_cache_is_after_eligibility_and_policy_change_invalidates(harness: Harness) -> None:
    async with harness.client() as client:
        first = await post_generate(client, body(), "cache-first")
        assert first.status_code == 200, first.text
        hit = await post_generate(client, body(), "cache-hit")
        assert hit.status_code == 200
        assert hit.json()["cache"]["status"] == "hit"
        assert hit.json()["route"]["endpoint"] == "low-cost-a"

        customer = await post_generate(client, body(data_class_hint="customer"), "customer")
        assert customer.status_code == 200
        assert customer.json()["cache"] == {"status": "bypassed", "reason": "data_class_not_cacheable"}
        assert customer.json()["route"]["endpoint"] == "strong-b"

        policy = await harness.store.get_policy_revision("faq-public", 1)
        assert policy is not None
        document = policy.document.model_copy(deep=True)
        document.eligible_endpoints = ["strong-b"]
        published = await client.put(
            "/v1/policies/faq-public",
            json={
                "document": document.model_dump(mode="json"),
                "base_revision": 1,
                "base_deployment_version": 1,
                "cohort_percent": 100,
                "activate_revision": None,
            },
            headers=headers(ADMIN_KEY),
        )
        assert published.status_code == 200, published.text
        changed = await post_generate(client, body(), "after-policy-change")
        assert changed.status_code == 200, changed.text
        assert changed.json()["decision"]["policy_revision"] == 2
        assert changed.json()["cache"]["status"] == "miss"
        assert changed.json()["route"]["endpoint"] == "strong-b"
        assert any(
            item["endpoint"] == "low-cost-a" and item["reason"] == "policy_excludes_endpoint"
            for item in changed.json()["decision"]["excluded"]
        )


@pytest.mark.asyncio
async def test_pre_output_retry_has_independent_reservations_and_clean_decision() -> None:
    provider = CountingAdapter(
        SimulatorAdapter(
            {"low-cost-a": SimulatorScenario(failure="rate_limited", retry_after_ms=1)}
        )
    )
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(), "retry")
            assert response.status_code == 200, response.text
            assert response.json()["route"]["endpoint"] == "strong-b"
            request_id = response.json()["request_id"]
            inspected = await client.get(f"/v1/requests/{request_id}", headers=headers())
            record = inspected.json()
            assert [(a["endpoint"], a["outcome"]) for a in record["attempts"]] == [
                ("low-cost-a", "rate_limited"),
                ("strong-b", "succeeded"),
            ]
            assert record["attempts"][0]["reservation_state"] == "voided"
            assert record["attempts"][1]["reservation_state"] == "settled"
            exclusions = record["decision"]["excluded"]
            assert len({item["endpoint"] for item in exclusions}) == len(exclusions)
            assert all(item["endpoint"] != "strong-b" for item in exclusions)
            assert any(item["endpoint"] == "low-cost-a" for item in exclusions)
        assert provider.calls == 2


@pytest.mark.asyncio
async def test_post_output_interruption_is_terminal_and_never_retries() -> None:
    provider = CountingAdapter(
        SimulatorAdapter(
            {
                "low-cost-a": SimulatorScenario(
                    chunks=("hello", " world"), disconnect_after_chunks=1
                )
            }
        )
    )
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(stream=True), "interrupt")
            assert response.status_code == 200
            events = sse_events(response.text)
            assert [name for name, _ in events] == ["decision", "token", "interrupted"]
            assert [data["sequence"] for _, data in events] == [0, 1, 2]
            assert events[-1][1]["error"]["code"] == "provider_disconnected"
            request_id = events[0][1]["request_id"]
            inspected = await client.get(f"/v1/requests/{request_id}", headers=headers())
            assert inspected.json()["status"] == "interrupted"
            assert len(inspected.json()["attempts"]) == 1
        assert provider.calls == 1


@pytest.mark.asyncio
async def test_budget_refusal_happens_before_provider_dispatch() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.sessions.begin() as session:
            budget = await session.get(Budget, ("tenant-dev", "monthly"))
            assert budget is not None
            budget.available_usd = Decimal("0")
        async with harness.client() as client:
            response = await post_generate(client, body(), "budget-refused")
            assert response.status_code == 429
            assert response.json()["error"]["code"] == "budget_exceeded"
            assert provider.calls == 0
            # The correlation ID is present on errors as well as successes.
            assert response.json()["correlation_id"]
            request_id = response.json()["correlation_id"]
            assert request_id


@pytest.mark.asyncio
async def test_missing_usage_leaves_reservation_held() -> None:
    provider = SimulatorAdapter({"low-cost-a": SimulatorScenario(missing_usage=True)})
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(), "missing-usage")
            assert response.status_code == 200, response.text
            assert response.json()["usage"]["settled_usd"] is None
            request_id = response.json()["request_id"]
            inspected = await client.get(f"/v1/requests/{request_id}", headers=headers())
            attempt = inspected.json()["attempts"][0]
            assert attempt["reservation_state"] == "held"
            assert attempt["settled_usd"] == "0E-18" or Decimal(attempt["settled_usd"]) == 0


@pytest.mark.asyncio
async def test_stream_replay_does_not_dispatch_or_charge_again() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            first = await post_generate(client, body(stream=True), "stream-replay")
            assert first.status_code == 200
            first_events = sse_events(first.text)
            assert first_events[-1][0] == "done"
            replay = await post_generate(client, body(stream=True), "stream-replay")
            assert replay.status_code == 200
            replay_events = sse_events(replay.text)
            assert replay_events[-1][0] == "done"
            assert replay_events[0][1]["request_id"] == first_events[0][1]["request_id"]
            assert replay_events[0][1]["idempotent_replay"] is True
        assert provider.calls == 1


@pytest.mark.asyncio
async def test_policy_cohort_rollback_and_stale_revision(harness: Harness) -> None:
    policy = await harness.store.get_policy_revision("faq-public", 1)
    assert policy is not None
    document = policy.document.model_copy(deep=True)
    document.default_quality_floor = 0.71
    async with harness.client() as client:
        published = await client.put(
            "/v1/policies/faq-public",
            json={
                "document": document.model_dump(mode="json"),
                "base_revision": 1,
                "base_deployment_version": 1,
                "cohort_percent": 50,
                "activate_revision": None,
            },
            headers=headers(ADMIN_KEY),
        )
        assert published.status_code == 200, published.text
        assert published.json()["revision"] == 2
        assert published.json()["is_current"] is False
        ids = [f"req-cohort-{index}" for index in range(30)]
        revisions = {
            (await harness.store.resolve_policy("faq-public", request_id)).revision
            for request_id in ids
        }
        assert revisions == {1, 2}
        pinned_id = next(
            request_id
            for request_id in ids
            if policy_cohort_bucket(request_id) < 50
        )
        pinned = await harness.store.resolve_policy("faq-public", pinned_id)
        assert pinned is not None and pinned.revision == 2
        stale = await client.put(
            "/v1/policies/faq-public",
            json={
                "document": document.model_dump(mode="json"),
                "base_revision": 1,
                "cohort_percent": None,
                "activate_revision": None,
            },
            headers=headers(ADMIN_KEY),
        )
        assert stale.status_code == 409
        rolled_back = await client.post(
            "/v1/policies/faq-public/rollback",
            json={
                "activate_revision": 1,
                "base_revision": 1,
                "base_deployment_version": 2,
            },
            headers=headers(ADMIN_KEY),
        )
        assert rolled_back.status_code == 200, rolled_back.text
        assert (await harness.store.resolve_policy("faq-public", pinned_id)).revision == 1
        assert pinned.revision == 2  # the in-flight resolved value remains pinned


@pytest.mark.asyncio
async def test_operator_elevation_is_explicit_and_audited(harness: Harness) -> None:
    async with harness.client() as client:
        created = await post_generate(client, body(), "elevation")
        request_id = created.json()["request_id"]
        denied = await client.get(f"/v1/requests/{request_id}", headers=headers(ADMIN_KEY))
        assert denied.status_code == 404
        elevated = await client.get(
            f"/v1/requests/{request_id}",
            headers={
                **headers(ADMIN_KEY),
                "X-Operator-Elevation": "true",
                "X-Operator-Reason": "incident investigation",
            },
        )
        assert elevated.status_code == 200, elevated.text
    async with harness.sessions() as session:
        audits = list((await session.scalars(select(AuditEvent))).all())
        assert any(item.action == "operator.elevate" for item in audits)


@pytest.mark.asyncio
async def test_schema_and_tool_validation_use_unprocessable(harness: Harness) -> None:
    async with harness.client() as client:
        invalid_schema = await post_generate(
            client, body(response_schema={"type": "not-a-real-type"}), "bad-schema"
        )
        assert invalid_schema.status_code == 422
        assert invalid_schema.json()["error"]["code"] == "unprocessable"
        duplicate_tools = await post_generate(
            client,
            body(tools=[{"name": "lookup", "parameters": {}}, {"name": "lookup", "parameters": {}}]),
            "bad-tools",
        )
        assert duplicate_tools.status_code == 422
        assert duplicate_tools.json()["error"]["code"] == "unprocessable"
        unknown_field = await post_generate(client, body(unexpected=True), "bad-field")
        assert unknown_field.status_code == 400
        assert unknown_field.json()["error"]["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_server_classification_and_unknown_task_fallback(harness: Harness) -> None:
    async with harness.client() as client:
        customer = await post_generate(
            client, body(input="Contact customer@example.com about account 123", data_class_hint="public"),
            "server-customer",
        )
        assert customer.status_code == 200, customer.text
        assert customer.json()["decision"]["data_class"] == "customer"
        assert customer.json()["route"]["endpoint"] == "strong-b"
        unknown = await post_generate(client, body(task_type="not-approved"), "unknown-task")
        assert unknown.status_code == 200, unknown.text
        assert unknown.json()["decision"]["task_type"] == "general"


@pytest.mark.asyncio
async def test_reused_correlation_header_does_not_collide(harness: Harness) -> None:
    async with harness.client() as client:
        first = await client.post(
            "/v1/generate",
            json=body(),
            headers={**headers(GENERATE_KEY, "correlation-1"), "X-Correlation-ID": "client-fixed"},
        )
        second = await client.post(
            "/v1/generate",
            json=body(),
            headers={**headers(GENERATE_KEY, "correlation-2"), "X-Correlation-ID": "client-fixed"},
        )
        assert first.status_code == second.status_code == 200
        assert first.json()["correlation_id"] != second.json()["correlation_id"]


@pytest.mark.asyncio
async def test_concurrent_idempotency_has_one_dispatch_and_loaded_replay() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            first, second = await asyncio.gather(
                post_generate(client, body(), "concurrent-key"),
                post_generate(client, body(), "concurrent-key"),
            )
            assert first.status_code == second.status_code == 200, (first.text, second.text)
            assert first.json()["request_id"] == second.json()["request_id"]
        assert provider.calls == 1
        async with harness.sessions() as session:
            from gateway.models import Attempt, Reservation

            assert len((await session.scalars(select(Attempt))).all()) == 1
            assert len((await session.scalars(select(Reservation))).all()) == 1


class FailingCache:
    async def get(self, key: str) -> Any:
        raise ConnectionError("cache unavailable")

    async def set(self, key: str, entry: Any, ttl_seconds: int) -> None:
        raise ConnectionError("cache unavailable")


@pytest.mark.asyncio
async def test_cache_outage_does_not_fail_paid_generation() -> None:
    async with make_harness(cache=FailingCache()) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(), "cache-outage")
            assert response.status_code == 200, response.text
            assert response.json()["cache"] == {"status": "bypassed", "reason": "cache_unavailable"}


@pytest.mark.asyncio
async def test_optional_body_logging_redacts_and_purges_expired_bodies() -> None:
    from gateway.models import Request, utcnow

    provider = SimulatorAdapter(
        {"low-cost-a": SimulatorScenario(chunks=("sk_abcdefgh123456",))}
    )
    async with make_harness(provider=provider) as harness:
        async with harness.sessions.begin() as session:
            tenant = await session.get(Tenant, "tenant-dev")
            assert tenant is not None
            tenant.logging_enabled = True
        async with harness.client() as client:
            response = await client.post(
                "/v1/generate", json=body(stream=True), headers=headers()
            )
            assert response.status_code == 200, response.text
            request_id = sse_events(response.text)[0][1]["request_id"]
            inspected = await client.get(f"/v1/requests/{request_id}", headers=headers())
            assert inspected.status_code == 200
            assert inspected.json()["output"] == "[redacted]"
        async with harness.sessions.begin() as session:
            row = await session.get(Request, request_id)
            assert row is not None
            row.response_body_expires_at = utcnow() - timedelta(seconds=1)
        async with harness.client() as client:
            expired_record = await client.get(f"/v1/requests/{request_id}", headers=headers())
            assert expired_record.status_code == 200
            assert expired_record.json()["output"] is None
        async with harness.sessions() as session:
            row = await session.get(Request, request_id)
            assert row is not None and row.response_body is None


@pytest.mark.asyncio
async def test_console_style_activation_publishes_existing_revision(harness: Harness) -> None:
    policy = await harness.store.get_policy_revision("faq-public", 1)
    assert policy is not None
    document = policy.document.model_copy(deep=True)
    document.default_quality_floor = 0.72
    async with harness.client() as client:
        saved = await client.put(
            "/v1/policies/faq-public",
            json={
                "document": document.model_dump(mode="json"),
                "base_revision": 1,
                "cohort_percent": None,
                "activate_revision": None,
            },
            headers=headers(ADMIN_KEY),
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["revision"] == 2
        assert saved.json()["is_current"] is False
        published = await client.put(
            "/v1/policies/faq-public",
            json={
                "document": document.model_dump(mode="json"),
                "base_revision": 2,
                "base_deployment_version": 1,
                "cohort_percent": 25,
                "activate_revision": 2,
            },
            headers=headers(ADMIN_KEY),
        )
        assert published.status_code == 200, published.text
        assert published.json()["revision"] == 2
        assert published.json()["cohort_percent"] == 25
        selected_id = next(
            f"req-{index}" for index in range(1000) if policy_cohort_bucket(f"req-{index}") < 25
        )
        fallback_id = next(
            f"req-{index}" for index in range(1000) if policy_cohort_bucket(f"req-{index}") >= 25
        )
        assert (await harness.store.resolve_policy("faq-public", selected_id)).revision == 2
        assert (await harness.store.resolve_policy("faq-public", fallback_id)).revision == 1
        mismatched = await client.put(
            "/v1/policies/faq-public",
            json={
                "document": policy.document.model_dump(mode="json"),
                "base_revision": 2,
                "base_deployment_version": 2,
                "cohort_percent": None,
                "activate_revision": 2,
            },
            headers=headers(ADMIN_KEY),
        )
        assert mismatched.status_code == 400
        rolled_back = await client.post(
            "/v1/policies/faq-public/rollback",
            json={
                "activate_revision": 1,
                "base_revision": 1,
                "base_deployment_version": 2,
            },
            headers=headers(ADMIN_KEY),
        )
        assert rolled_back.status_code == 200, rolled_back.text
        assert (await harness.store.resolve_policy("faq-public", selected_id)).revision == 1
