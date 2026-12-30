"""Regressions from the final full-suite and independent-review loop."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select

from gateway.api.deps import build_runtime
from gateway.config import Settings
from gateway.contracts import (
    BudgetStoreUnavailable,
    DataClass,
    GenerateRequest,
    ProviderChunk,
    ProviderFailure,
)
from gateway.models import RoutePolicy, Tenant
from gateway.providers import HTTPProviderAdapter, SimulatorAdapter, SimulatorScenario
from gateway.security import AuthContext
from gateway.services.health import HealthDecision, HealthSnapshot, InMemoryHealthStore
from gateway.services.ledger import PostgresLedger
from test_api import (
    ADMIN_KEY,
    GENERATE_KEY,
    CountingAdapter,
    body,
    headers,
    make_harness,
    post_generate,
    sse_events,
)
from test_asgi_disconnect import drive_disconnect
from test_review_regressions import Clock, OverUsageStreamAdapter


def direct_auth() -> AuthContext:
    return AuthContext(
        tenant_id="tenant-dev",
        key_id="key-dev-generate",
        scopes=frozenset({"generate"}),
        data_class=DataClass.PUBLIC,
    )


class VisibleFailureAdapter:
    def __init__(self, code: str = "provider_unavailable", *, visible: bool) -> None:
        self.code = code
        self.visible = visible
        self.calls = 0

    async def generate(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        raise AssertionError("non-streaming dispatch was not expected")

    def stream(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        self.calls += 1
        return self._stream()

    async def _stream(self) -> Any:
        if self.visible:
            yield ProviderChunk(text="visible")
        raise ProviderFailure(self.code, "provider failed", retryable=False)


@pytest.mark.asyncio
async def test_post_output_failure_without_usage_keeps_reservation_held() -> None:
    provider = VisibleFailureAdapter(visible=True)
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(stream=True), "post-output-hold")
            events = sse_events(response.text)
            assert events[-1][0] == "interrupted"
            request_id = events[0][1]["request_id"]
        row = await harness.store.get_request(request_id, tenant_id="tenant-dev")
        assert row is not None and row.status == "interrupted"
        attempt = row.attempts[0]
        assert attempt.outcome == "interrupted"
        assert attempt.reservation is not None
        assert attempt.reservation.state == "held"
        budget = await harness.store.get_budget("tenant-dev", "monthly")
        assert budget is not None
        assert budget.available_usd == budget.limit_usd - attempt.reservation.reserved_usd


@pytest.mark.asyncio
async def test_explicit_http_rejection_voids_reservation() -> None:
    calls = 0

    def reject(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            422,
            json={
                "error": {
                    "code": "invalid_request",
                    "message": "bad request",
                    "retryable": False,
                }
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(reject))
    adapter = HTTPProviderAdapter("http://simulator", client=http_client)
    try:
        async with make_harness(provider=adapter) as harness:
            async with harness.client() as client:
                response = await post_generate(client, body(), "explicit-rejection")
                assert response.status_code == 503, response.text
            row = await harness.store.get_request_by_idempotency(
                "tenant-dev", "explicit-rejection"
            )
            assert row is not None
            reservation = row.attempts[0].reservation
            assert reservation is not None and reservation.state == "voided"
            budget = await harness.store.get_budget("tenant-dev", "monthly")
            assert budget is not None and budget.available_usd == budget.limit_usd
        assert calls == 1
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_preoutput_error_code_matches_replay() -> None:
    provider = VisibleFailureAdapter("rate_limited", visible=False)
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            first = await post_generate(client, body(stream=True), "error-code-replay")
            replay = await post_generate(client, body(stream=True), "error-code-replay")
            first_events = sse_events(first.text)
            replay_events = sse_events(replay.text)
            assert first_events[-1][0] == replay_events[-1][0] == "error"
            assert first_events[-1][1]["error"]["code"] == "rate_limited"
            assert replay_events[-1][1]["error"]["code"] == "rate_limited"
        assert provider.calls == 1


@pytest.mark.asyncio
async def test_stream_admission_errors_are_structured() -> None:
    async with make_harness() as harness:
        async with harness.client() as client:
            unknown = await client.post(
                "/v1/generate",
                json=body(policy="missing-policy", stream=True),
                headers=headers(GENERATE_KEY, "unknown-stream"),
            )
            assert unknown.status_code == 404, unknown.text
            assert unknown.json()["error"]["code"] == "not_found"

            created = await post_generate(client, body(), "stream-conflict")
            assert created.status_code == 200
            conflict = await client.post(
                "/v1/generate",
                json=body(input="different body", stream=True),
                headers=headers(GENERATE_KEY, "stream-conflict"),
            )
            assert conflict.status_code == 409, conflict.text
            assert conflict.json()["error"]["code"] == "idempotency_conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_cancellation_after_insert_before_state_return(stream: bool) -> None:
    async with make_harness() as harness:
        original = harness.store.get_or_create_request
        inserted = asyncio.Event()
        release = asyncio.Event()

        async def blocked_insert(**kwargs: Any) -> Any:
            result = await original(**kwargs)
            inserted.set()
            await release.wait()
            return result

        harness.store.get_or_create_request = blocked_insert
        correlation_id = f"corr-admission-cancel-{stream}"
        key = f"admission-cancel-{stream}"

        async def consume() -> None:
            if stream:
                async for _ in harness.service.stream_generate(
                    auth=direct_auth(),
                    payload=GenerateRequest.model_validate(body(stream=True)),
                    idempotency_key=key,
                    correlation_id=correlation_id,
                    trace_id="trace-admission-cancel",
                    admission_started=time.monotonic(),
                ):
                    pass
            else:
                await harness.service.generate(
                    auth=direct_auth(),
                    payload=GenerateRequest.model_validate(body()),
                    idempotency_key=key,
                    correlation_id=correlation_id,
                    trace_id="trace-admission-cancel",
                    admission_started=time.monotonic(),
                )

        task = asyncio.create_task(consume())
        await inserted.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        row = await harness.store.get_request_by_correlation_id(
            correlation_id, tenant_id="tenant-dev"
        )
        assert row is not None
        assert row.status == "failed"
        assert row.failure_code == "cancelled"
        replay = await harness.store.get_request_by_idempotency("tenant-dev", key)
        assert replay is not None and replay.status == "failed"


@pytest.mark.asyncio
async def test_cached_visible_output_disconnect_is_interrupted() -> None:
    provider = SimulatorAdapter(
        {"low-cost-a": SimulatorScenario(chunks=("visible",))}
    )
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            warmed = await post_generate(client, body(stream=True), "cache-warm-stream")
            assert warmed.status_code == 200, warmed.text
            assert sse_events(warmed.text)[-1][0] == "done"
        key = "cached-visible-disconnect"
        await drive_disconnect(harness.app, body(stream=True), key)
        row = await harness.store.get_request_by_idempotency("tenant-dev", key)
        assert row is not None
        assert row.cache_status == "hit"
        assert row.status == "interrupted"
        assert row.replay_body == "visible"
        replay = [
            event
            async for event in harness.service._replay_stream(row)
        ]
        assert sse_events("".join(replay))[-1][0] == "interrupted"


@pytest.mark.asyncio
async def test_settlement_conflict_preserves_reported_usage() -> None:
    async with make_harness(provider=OverUsageStreamAdapter()) as harness:
        async with harness.client() as client:
            response = await post_generate(client, body(stream=True), "over-usage")
            events = sse_events(response.text)
            assert events[-1][0] == "interrupted"
            request_id = events[0][1]["request_id"]
        row = await harness.store.get_request(request_id, tenant_id="tenant-dev")
        assert row is not None
        attempt = row.attempts[0]
        assert attempt.outcome == "reconciliation_required"
        assert attempt.input_tokens == 1_000_000
        assert attempt.output_tokens == 1_000_000
        assert attempt.cost_usd is not None
        assert attempt.reservation is not None
        assert attempt.reservation.state == "held"
        usage = row.decision_document["usage"]
        assert usage["input_tokens"] == 1_000_000
        assert usage["output_tokens"] == 1_000_000


class CommitThenErrorLedger:
    def __init__(self, operation: str) -> None:
        self.operation = operation
        self.delegate: PostgresLedger | None = None

    async def reserve(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        result = await self.delegate.reserve(**kwargs)
        if self.operation == "reserve":
            raise BudgetStoreUnavailable("commit outcome lost")
        return result

    async def settle(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        result = await self.delegate.settle(**kwargs)
        if self.operation == "settle":
            raise BudgetStoreUnavailable("commit outcome lost")
        return result

    async def void(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.void(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["reserve", "settle"])
async def test_committed_store_errors_are_reconciled(operation: str) -> None:
    ledger = CommitThenErrorLedger(operation)
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider, ledger=ledger) as harness:
        ledger.delegate = PostgresLedger(harness.sessions)
        key = f"commit-error-{operation}"
        async with harness.client() as client:
            response = await post_generate(client, body(), key)
            assert response.status_code == 503, response.text
        row = await harness.store.get_request_by_idempotency("tenant-dev", key)
        assert row is not None
        attempt = row.attempts[0]
        assert attempt.outcome == "reconciliation_required"
        reservation = attempt.reservation
        assert reservation is not None
        usage = row.decision_document["usage"]
        if operation == "reserve":
            assert reservation.state == "held"
            assert provider.calls == 0
            assert Decimal(usage["estimated_reserved_usd"]) == reservation.reserved_usd
        else:
            assert reservation.state == "settled"
            assert provider.calls == 1
            assert attempt.input_tokens is not None
            assert attempt.output_tokens is not None
            assert Decimal(usage["settled_usd"]) == reservation.settled_usd
            assert usage["input_tokens"] == attempt.input_tokens
            assert usage["output_tokens"] == attempt.output_tokens


@pytest.mark.asyncio
async def test_elevated_inspection_withholds_logged_output() -> None:
    provider = SimulatorAdapter(
        {"low-cost-a": SimulatorScenario(chunks=("customer account details",))}
    )
    async with make_harness(provider=provider) as harness:
        async with harness.sessions.begin() as session:
            tenant = await session.get(Tenant, "tenant-dev")
            assert tenant is not None
            tenant.logging_enabled = True
        async with harness.client() as client:
            created = await post_generate(client, body(), "elevated-privacy")
            request_id = created.json()["request_id"]
            owner = await client.get(
                f"/v1/requests/{request_id}", headers=headers(GENERATE_KEY)
            )
            assert owner.json()["output"] == "customer account details"
            elevated = await client.get(
                f"/v1/requests/{request_id}",
                headers={
                    **headers(ADMIN_KEY),
                    "X-Operator-Elevation": "true",
                    "X-Operator-Reason": "privacy regression",
                },
            )
            assert elevated.status_code == 200, elevated.text
            assert elevated.json()["output"] is None
            assert elevated.json()["attempts"]


async def put_policy(
    client: httpx.AsyncClient,
    document: Any,
    *,
    base_revision: int,
    base_deployment_version: int | None,
    cohort_percent: int | None,
    activate_revision: int | None,
) -> httpx.Response:
    return await client.put(
        "/v1/policies/faq-public",
        json={
            "document": document.model_dump(mode="json"),
            "base_revision": base_revision,
            "base_deployment_version": base_deployment_version,
            "cohort_percent": cohort_percent,
            "activate_revision": activate_revision,
        },
        headers=headers(ADMIN_KEY),
    )


@pytest.mark.asyncio
async def test_older_revision_cannot_be_published_to_cohort() -> None:
    async with make_harness() as harness:
        original = await harness.store.get_policy_revision("faq-public", 1)
        assert original is not None
        revised = original.document.model_copy(deep=True)
        revised.default_quality_floor = 0.72
        async with harness.client() as client:
            created = await put_policy(
                client,
                revised,
                base_revision=1,
                base_deployment_version=1,
                cohort_percent=100,
                activate_revision=None,
            )
            assert created.status_code == 200, created.text
            rejected = await put_policy(
                client,
                original.document,
                base_revision=2,
                base_deployment_version=2,
                cohort_percent=50,
                activate_revision=1,
            )
            assert rejected.status_code == 400, rejected.text
        async with harness.sessions() as session:
            rows = list(
                (
                    await session.scalars(
                        select(RoutePolicy).where(RoutePolicy.name == "faq-public")
                    )
                ).all()
            )
            assert next(row for row in rows if row.revision == 2).is_current
            assert next(row for row in rows if row.revision == 1).cohort_percent == 0
            assert {row.deployment_version for row in rows} == {2}


@pytest.mark.asyncio
async def test_deployment_version_allows_only_one_concurrent_writer() -> None:
    async with make_harness() as harness:
        original = await harness.store.get_policy_revision("faq-public", 1)
        assert original is not None
        second = original.document.model_copy(deep=True)
        second.default_quality_floor = 0.72
        third = original.document.model_copy(deep=True)
        third.default_quality_floor = 0.73
        async with harness.client() as client:
            for revision, document in ((1, second), (2, third)):
                saved = await put_policy(
                    client,
                    document,
                    base_revision=revision,
                    base_deployment_version=1,
                    cohort_percent=None,
                    activate_revision=None,
                )
                assert saved.status_code == 200, saved.text
            first, second_result = await asyncio.gather(
                put_policy(
                    client,
                    second,
                    base_revision=3,
                    base_deployment_version=1,
                    cohort_percent=25,
                    activate_revision=2,
                ),
                put_policy(
                    client,
                    third,
                    base_revision=3,
                    base_deployment_version=1,
                    cohort_percent=75,
                    activate_revision=3,
                ),
            )
            assert sorted([first.status_code, second_result.status_code]) == [200, 409]
        async with harness.sessions() as session:
            rows = list(
                (
                    await session.scalars(
                        select(RoutePolicy).where(RoutePolicy.name == "faq-public")
                    )
                ).all()
            )
            assert {row.deployment_version for row in rows} == {2}
            assert sum(
                not row.is_current and row.cohort_percent > 0 for row in rows
            ) == 1
            assert next(row for row in rows if row.is_current).cohort_percent == 100


class HangingQuota:
    async def enforce(self, tenant_id: str, limit: int) -> Any:
        await asyncio.Event().wait()


class HangingCache:
    async def get(self, key: str) -> Any:
        await asyncio.Event().wait()

    async def set(self, key: str, entry: Any, ttl_seconds: int) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", ["quota", "cache"])
async def test_hanging_redis_dependency_is_bounded(dependency: str) -> None:
    provider = CountingAdapter(SimulatorAdapter())
    cache = HangingCache() if dependency == "cache" else None
    async with make_harness(provider=provider, cache=cache) as harness:
        if dependency == "quota":
            harness.service.quota = HangingQuota()
        started = time.monotonic()
        async with harness.client() as client:
            response = await asyncio.wait_for(
                post_generate(client, body(first_token_ms=1000), f"hanging-{dependency}"),
                timeout=3,
            )
        elapsed = time.monotonic() - started
        assert response.status_code == 503, response.text
        assert elapsed < 3
        assert provider.calls == 0
        if dependency == "quota":
            assert response.json()["error"]["code"] == "quota_store_unavailable"


class LostAcquireHealth:
    def __init__(self, delegate: InMemoryHealthStore) -> None:
        self.delegate = delegate
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def snapshot(self, endpoint_id: str) -> HealthSnapshot:
        return await self.delegate.snapshot(endpoint_id)

    async def acquire(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> HealthDecision:
        decision = await self.delegate.acquire(endpoint_id, owner_id=owner_id)
        self.started.set()
        await self.release.wait()
        return decision

    async def release_probe(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> None:
        await self.delegate.release_probe(endpoint_id, owner_id=owner_id)

    async def record_success(
        self,
        endpoint_id: str,
        ttft_ms: float | None = None,
        *,
        owner_id: str | None = None,
    ) -> HealthSnapshot:
        return await self.delegate.record_success(
            endpoint_id, ttft_ms, owner_id=owner_id
        )

    async def record_provider_failure(
        self, endpoint_id: str, failure: Any, *, owner_id: str | None = None
    ) -> HealthSnapshot:
        return await self.delegate.record_provider_failure(
            endpoint_id, failure, owner_id=owner_id
        )


@pytest.mark.asyncio
async def test_lost_probe_acquire_response_is_released() -> None:
    clock = Clock()
    delegate = InMemoryHealthStore(clock=clock, open_seconds=30)
    for _ in range(5):
        await delegate.record_provider_failure(
            "low-cost-a", ProviderFailure("timeout", "timeout", retryable=True)
        )
    clock.now = 31.0
    health = LostAcquireHealth(delegate)
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider, health=health) as harness:
        task = asyncio.create_task(
            harness.service.generate(
                auth=direct_auth(),
                payload=GenerateRequest.model_validate(body()),
                idempotency_key="lost-probe-acquire",
                correlation_id="corr-lost-probe-acquire",
                trace_id="trace-lost-probe-acquire",
                admission_started=time.monotonic(),
            )
        )
        await health.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        health.release.set()
        decision = await delegate.acquire("low-cost-a", owner_id="next-attempt")
        assert decision.allowed and decision.half_open
        row = await harness.store.get_request_by_idempotency(
            "tenant-dev", "lost-probe-acquire"
        )
        assert row is not None
        assert row.attempts[0].reservation is not None
        assert row.attempts[0].reservation.state == "held"
        assert provider.calls == 0


class DeadlineHealth:
    def __init__(self, clock: Clock, advance_seconds: float) -> None:
        self.clock = clock
        self.advance_seconds = advance_seconds
        self.acquire_calls = 0

    async def snapshot(self, endpoint_id: str) -> HealthSnapshot:
        return HealthSnapshot(endpoint_id=endpoint_id, rolling_ttft_ms=1)

    async def acquire(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> HealthDecision:
        self.acquire_calls += 1
        self.clock.advance(self.advance_seconds)
        return HealthDecision(endpoint_id=endpoint_id, allowed=True)

    async def release_probe(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> None:
        return None

    async def record_success(
        self,
        endpoint_id: str,
        ttft_ms: float | None = None,
        *,
        owner_id: str | None = None,
    ) -> None:
        return None

    async def record_provider_failure(
        self, endpoint_id: str, failure: Any, *, owner_id: str | None = None
    ) -> None:
        return None


class AdvanceReserveLedger:
    def __init__(self, clock: Clock, advance_seconds: float) -> None:
        self.clock = clock
        self.advance_seconds = advance_seconds
        self.delegate: PostgresLedger | None = None

    async def reserve(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        result = await self.delegate.reserve(**kwargs)
        self.clock.advance(self.advance_seconds)
        return result

    async def settle(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.settle(**kwargs)

    async def void(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.void(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["reserve", "acquire"])
@pytest.mark.parametrize("stream", [False, True])
async def test_post_reservation_deadline_voids_unused_reservation(
    stage: str, stream: bool
) -> None:
    clock = Clock()
    clock.now = 1_000.0
    health = DeadlineHealth(clock, 2.0 if stage == "acquire" else 0.0)
    ledger = AdvanceReserveLedger(clock, 2.0 if stage == "reserve" else 0.0)
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider, health=health, ledger=ledger) as harness:
        ledger.delegate = PostgresLedger(harness.sessions)
        key = f"deadline-{stage}-{stream}"
        with (
            patch("gateway.api.routes.time", SimpleNamespace(monotonic=clock)),
            patch("gateway.services.gateway.time", SimpleNamespace(monotonic=clock)),
        ):
            async with harness.client() as client:
                response = await post_generate(
                    client, body(first_token_ms=1000, stream=stream), key
                )
        if stream:
            events = sse_events(response.text)
            assert events[-1][0] == "error", response.text
            assert events[-1][1]["error"]["code"] == "no_eligible_endpoint_available"
        else:
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] == "no_eligible_endpoint_available"
        row = await harness.store.get_request_by_idempotency("tenant-dev", key)
        assert row is not None and row.status == "failed"
        attempt = row.attempts[0]
        assert attempt.outcome == "endpoint_unavailable"
        assert attempt.reservation is not None
        assert attempt.reservation.state == "voided"
        assert attempt.reservation.void_reason == "deadline_exceeded_before_dispatch"
        budget = await harness.store.get_budget("tenant-dev", "monthly")
        assert budget is not None and budget.available_usd == budget.limit_usd
        assert health.acquire_calls == (1 if stage == "acquire" else 0)
        assert provider.calls == 0


@pytest.mark.asyncio
async def test_redis_client_has_finite_timeouts() -> None:
    settings = Settings(
        redis_socket_connect_timeout_seconds=0.25,
        redis_socket_timeout_seconds=0.5,
    )
    with (
        patch("gateway.api.deps.get_settings", return_value=settings),
        patch("gateway.api.deps.redis.from_url", return_value=object()) as from_url,
    ):
        service, _ = build_runtime()
        await service.runtime.engine.dispose()
    kwargs = from_url.call_args.kwargs
    assert kwargs["socket_connect_timeout"] == 0.25
    assert kwargs["socket_timeout"] == 0.5
