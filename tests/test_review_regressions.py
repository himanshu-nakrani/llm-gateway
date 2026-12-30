"""Focused reproductions for the independent integration review findings."""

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

from gateway.contracts import (
    BudgetStoreUnavailable,
    DataClass,
    EndpointSpec,
    GenerateRequest,
    ProviderChunk,
    ProviderFailure,
    Usage,
)
from gateway.models import Request, Reservation
from gateway.providers import HTTPProviderAdapter, SimulatorAdapter, SimulatorScenario
from gateway.security import AuthContext
from gateway.services.health import HealthDecision, HealthSnapshot, InMemoryHealthStore
from gateway.services.ledger import PostgresLedger
from test_api import (
    GENERATE_KEY,
    CountingAdapter,
    body,
    headers,
    make_harness,
    post_generate,
    sse_events,
)


class BlockingStreamAdapter:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def generate(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        raise AssertionError("non-streaming dispatch was not expected")

    def stream(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        self.calls += 1
        return self._stream()

    async def _stream(self) -> Any:
        self.started.set()
        await self.release.wait()
        yield ProviderChunk(
            text="late",
            usage=Usage(input_tokens=1, output_tokens=1),
            finish_reason="stop",
        )


class SettlementOutage:
    def __init__(self) -> None:
        self.delegate: PostgresLedger | None = None

    async def reserve(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.reserve(**kwargs)

    async def void(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.void(**kwargs)

    async def settle(self, **kwargs: Any) -> Any:
        raise BudgetStoreUnavailable("forced settlement outage")


@pytest.mark.asyncio
async def test_keyed_replay_is_exact_but_inspection_is_redacted_or_empty() -> None:
    provider = SimulatorAdapter(
        {"low-cost-a": SimulatorScenario(chunks=("sk_abcdefgh123456",))}
    )
    async with make_harness(provider=provider) as harness:
        async with harness.sessions.begin() as session:
            from gateway.models import Tenant

            tenant = await session.get(Tenant, "tenant-dev")
            assert tenant is not None
            tenant.logging_enabled = True
        async with harness.client() as client:
            first = await post_generate(client, body(), "keyed-privacy")
            assert first.status_code == 200
            assert first.json()["output"] == "sk_abcdefgh123456"
            replay = await post_generate(client, body(), "keyed-privacy")
            assert replay.json()["output"] == "sk_abcdefgh123456"
            inspected = await client.get(
                f"/v1/requests/{first.json()['request_id']}", headers=headers()
            )
            assert inspected.json()["output"] == "[redacted]"
            async with harness.sessions.begin() as session:
                from gateway.models import Tenant

                tenant = await session.get(Tenant, "tenant-dev")
                assert tenant is not None
                tenant.logging_enabled = False
            second = await post_generate(client, body(), "keyed-no-logging")
            inspected_second = await client.get(
                f"/v1/requests/{second.json()['request_id']}", headers=headers()
            )
            assert inspected_second.json()["output"] is None
            replay_second = await post_generate(client, body(), "keyed-no-logging")
            assert replay_second.json()["output"] == "sk_abcdefgh123456"


@pytest.mark.asyncio
async def test_lost_http_response_is_held_and_not_retried() -> None:
    calls: list[httpx.Request] = []

    def lose_response(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ReadError("response lost", request=request)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lose_response))
    adapter = HTTPProviderAdapter("http://simulator", client=http_client)
    try:
        async with make_harness(provider=adapter) as harness:
            async with harness.client() as client:
                response = await post_generate(client, body(), "lost-http")
                assert response.status_code == 503, response.text
            assert len(calls) == 1
            async with harness.sessions() as session:
                request_id = await session.scalar(select(Request.id).order_by(Request.created_at.desc()))
            record = await harness.store.get_request(request_id, tenant_id="tenant-dev")
            assert record is not None
            assert record.attempts[0].reservation is not None
            assert record.attempts[0].reservation.state == "held"
            assert len(record.attempts) == 1
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_explicit_http_rejection_can_retry_but_lost_response_cannot() -> None:
    calls: list[httpx.Request] = []

    def reject_cheap(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("low-cost-a/generate"):
            return httpx.Response(
                503,
                json={"error": {"code": "provider_unavailable", "message": "down", "retryable": True}},
            )
        return httpx.Response(
            200,
            json={
                "text": "strong-ok",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "finish_reason": "stop",
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(reject_cheap))
    adapter = HTTPProviderAdapter("http://simulator", client=http_client)
    try:
        async with make_harness(provider=adapter) as harness:
            async with harness.client() as client:
                response = await post_generate(client, body(), "http-rejection")
                assert response.status_code == 200, response.text
                assert response.json()["route"]["endpoint"] == "strong-b"
            assert len(calls) == 2
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_inflight_replay_waits_for_original_terminal_result() -> None:
    provider = BlockingStreamAdapter()
    async with make_harness(
        provider=provider,
        settings_overrides={
            "idempotency_replay_timeout_seconds": 2,
            "idempotency_poll_interval_seconds": 0.001,
        },
    ) as harness:
        async with harness.client() as client:
            first_task = asyncio.create_task(post_generate(client, body(stream=True), "inflight"))
            await provider.started.wait()
            second_task = asyncio.create_task(post_generate(client, body(stream=True), "inflight"))
            await asyncio.sleep(0.03)
            assert not second_task.done()
            provider.release.set()
            first, second = await asyncio.gather(first_task, second_task)
            assert first.status_code == second.status_code == 200
            first_events = sse_events(first.text)
            second_events = sse_events(second.text)
            assert first_events[-1][0] == second_events[-1][0] == "done"
            assert first_events[0][1]["request_id"] == second_events[0][1]["request_id"]
            assert second_events[0][1]["idempotent_replay"] is True
        assert provider.calls == 1


@pytest.mark.asyncio
async def test_settlement_outage_after_output_is_interrupted_and_held() -> None:
    ledger = SettlementOutage()
    provider = SimulatorAdapter(
        {"low-cost-a": SimulatorScenario(chunks=("visible", " partial"), disconnect_after_chunks=1)}
    )
    async with make_harness(provider=provider, ledger=ledger) as harness:
        ledger.delegate = PostgresLedger(harness.sessions)
        async with harness.client() as client:
            response = await post_generate(client, body(stream=True), "settlement-outage")
            events = sse_events(response.text)
            assert [name for name, _ in events] == ["decision", "token", "interrupted"]
            request_id = events[0][1]["request_id"]
            record = await client.get(f"/v1/requests/{request_id}", headers=headers())
            assert record.json()["status"] == "interrupted"
            assert record.json()["attempts"][0]["reservation_state"] == "held"


@pytest.mark.asyncio
async def test_admission_delay_consumes_first_token_deadline() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        original = harness.store.resolve_policy

        async def slow_resolve(name: str, request_id: str) -> Any:
            await asyncio.sleep(0.05)
            return await original(name, request_id)

        harness.store.resolve_policy = slow_resolve
        async with harness.client() as client:
            response = await post_generate(client, body(first_token_ms=1), "admission-deadline")
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] == "no_eligible_endpoint_available"
        assert provider.calls == 0
        async with harness.sessions() as session:
            assert len((await session.scalars(select(Reservation))).all()) == 0


@pytest.mark.asyncio
async def test_oversized_tool_description_is_excluded_before_dispatch() -> None:
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(
                client,
                body(tools=[{"name": "lookup", "description": "x" * 40_000, "parameters": {}}]),
                "tool-description-context",
            )
            assert response.status_code in {403, 422}
            reasons = response.json()["error"]["reasons"]
            assert any(item.get("reason") == "context_too_long" for item in reasons)
        assert provider.calls == 0


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.asyncio
async def test_cancelled_half_open_stream_releases_probe_and_holds_charge() -> None:
    clock = Clock()
    health = InMemoryHealthStore(clock=clock, open_seconds=30)
    for _ in range(5):
        await health.record_failure("low-cost-a", retryable=True)
    clock.now = 31.0
    provider = BlockingStreamAdapter()
    async with make_harness(provider=provider, health=health) as harness:
        auth = AuthContext(
            tenant_id="tenant-dev",
            key_id="key-dev-generate",
            scopes=frozenset({"generate"}),
            data_class=DataClass.PUBLIC,
        )
        payload = GenerateRequest.model_validate(body(stream=True))

        async def consume() -> None:
            async for _ in harness.service.stream_generate(
                auth=auth,
                payload=payload,
                idempotency_key="cancel-probe",
                correlation_id="corr-cancel-probe",
                trace_id="trace-cancel-probe",
                admission_started=time.monotonic(),
            ):
                pass

        task = asyncio.create_task(consume())
        await provider.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        decision = await health.acquire("low-cost-a")
        assert decision.allowed
        assert not decision.probe_in_flight
        async with harness.sessions() as session:
            reservations = list((await session.scalars(select(Reservation))).all())
            assert len(reservations) == 1
            assert reservations[0].state == "held"


@pytest.mark.asyncio
async def test_disconnects_open_and_reopen_health_breaker() -> None:
    clock = Clock()
    health = InMemoryHealthStore(clock=clock, open_seconds=30)
    failure = ProviderFailure("provider_disconnected", "lost response", retryable=False)
    for _ in range(5):
        await health.record_provider_failure("low-cost-a", failure)
    assert (await health.snapshot("low-cost-a")).circuit_open
    clock.now = 31.0
    probe = await health.acquire("low-cost-a")
    assert probe.allowed and probe.half_open
    await health.record_provider_failure("low-cost-a", failure)
    assert (await health.snapshot("low-cost-a")).circuit_open


class BlockingCache:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def get(self, key: str) -> Any:
        return None

    async def set(self, key: str, entry: Any, ttl_seconds: int) -> None:
        self.started.set()
        await self.release.wait()


def direct_auth() -> AuthContext:
    return AuthContext(
        tenant_id="tenant-dev",
        key_id="key-dev-generate",
        scopes=frozenset({"generate"}),
        data_class=DataClass.PUBLIC,
    )


@pytest.mark.asyncio
async def test_cancellation_after_completion_preserves_successful_attempt() -> None:
    cache = BlockingCache()
    async with make_harness(cache=cache) as harness:
        task = asyncio.create_task(
            harness.service.generate(
                auth=direct_auth(),
                payload=GenerateRequest.model_validate(body()),
                idempotency_key="cancel-after-complete",
                correlation_id="corr-cancel-after-complete",
                trace_id="trace-cancel-after-complete",
                admission_started=time.monotonic(),
            )
        )
        await cache.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        cache.release.set()
        row = await harness.store.get_request_by_idempotency("tenant-dev", "cancel-after-complete")
        assert row is not None
        assert row.status == "succeeded"
        assert row.attempts[0].outcome == "succeeded"
        assert all(event.event_type != "attempt.cancelled" for event in row.events)


@pytest.mark.asyncio
async def test_cancellation_before_attempt_finalizes_keyed_request() -> None:
    async with make_harness() as harness:
        original = harness.store.get_endpoint_facts
        started = asyncio.Event()
        blocker = asyncio.Event()

        async def blocked_facts(*args: Any, **kwargs: Any) -> Any:
            started.set()
            await blocker.wait()
            return await original(*args, **kwargs)

        harness.store.get_endpoint_facts = blocked_facts
        task = asyncio.create_task(
            harness.service.generate(
                auth=direct_auth(),
                payload=GenerateRequest.model_validate(body()),
                idempotency_key="cancel-before-attempt",
                correlation_id="corr-cancel-before-attempt",
                trace_id="trace-cancel-before-attempt",
                admission_started=time.monotonic(),
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        blocker.set()
        harness.store.get_endpoint_facts = original
        row = await harness.store.get_request_by_idempotency("tenant-dev", "cancel-before-attempt")
        assert row is not None
        assert row.status == "failed"
        assert row.failure_code == "cancelled"
        replay = await harness.service.generate(
            auth=direct_auth(),
            payload=GenerateRequest.model_validate(body()),
            idempotency_key="cancel-before-attempt",
            correlation_id="corr-cancel-before-attempt-replay",
            trace_id="trace-cancel-before-attempt-replay",
            admission_started=time.monotonic(),
        )
        assert replay.status == "failed"


class StaticHealth:
    def __init__(self, ttfts: dict[str, float]) -> None:
        self.ttfts = ttfts

    async def snapshot(self, endpoint_id: str) -> HealthSnapshot:
        return HealthSnapshot(endpoint_id=endpoint_id, rolling_ttft_ms=self.ttfts[endpoint_id])

    async def acquire(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> HealthDecision:
        return HealthDecision(endpoint_id=endpoint_id, allowed=True)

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


@pytest.mark.asyncio
async def test_initial_ranking_uses_remaining_deadline() -> None:
    health = StaticHealth({"low-cost-a": 800.0, "strong-b": 300.0, "private-c": 100.0})
    provider = CountingAdapter(SimulatorAdapter())
    clock = Clock()
    clock.now = 1_000.0
    async with make_harness(provider=provider, health=health) as harness:
        original = harness.store.resolve_policy

        async def slow_resolve(name: str, request_id: str) -> Any:
            clock.advance(0.6)
            return await original(name, request_id)

        harness.store.resolve_policy = slow_resolve
        with (
            patch("gateway.api.routes.time", SimpleNamespace(monotonic=clock)),
            patch("gateway.services.gateway.time", SimpleNamespace(monotonic=clock)),
        ):
            async with harness.client() as client:
                response = await post_generate(
                    client, body(first_token_ms=1000), "remaining-deadline"
                )
                assert response.status_code == 200, response.text
                assert response.json()["route"]["endpoint"] == "strong-b"
        assert provider.calls == 1


class BlockingHealth:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def snapshot(self, endpoint_id: str) -> HealthSnapshot:
        return HealthSnapshot(endpoint_id=endpoint_id, rolling_ttft_ms=1)

    async def acquire(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> HealthDecision:
        return HealthDecision(endpoint_id=endpoint_id, allowed=True)

    async def record_success(
        self,
        endpoint_id: str,
        ttft_ms: float | None = None,
        *,
        owner_id: str | None = None,
    ) -> None:
        self.started.set()
        await self.release.wait()

    async def record_provider_failure(
        self, endpoint_id: str, failure: Any, *, owner_id: str | None = None
    ) -> None:
        return None

    async def release_probe(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> None:
        return None


@pytest.mark.asyncio
async def test_cancellation_during_health_recording_preserves_provider_outcome() -> None:
    health = BlockingHealth()
    async with make_harness(health=health) as harness:
        task = asyncio.create_task(
            harness.service.generate(
                auth=direct_auth(),
                payload=GenerateRequest.model_validate(body()),
                idempotency_key="cancel-health-record",
                correlation_id="corr-cancel-health-record",
                trace_id="trace-cancel-health-record",
                admission_started=time.monotonic(),
            )
        )
        await health.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        health.release.set()
        row = await harness.store.get_request_by_idempotency("tenant-dev", "cancel-health-record")
        assert row is not None
        assert row.status == "succeeded"
        assert row.attempts[0].outcome == "succeeded"
        assert all(event.event_type != "attempt.cancelled" for event in row.events)
        replay = await harness.service.generate(
            auth=direct_auth(),
            payload=GenerateRequest.model_validate(body()),
            idempotency_key="cancel-health-record",
            correlation_id="corr-cancel-health-record-replay",
            trace_id="trace-cancel-health-record-replay",
            admission_started=time.monotonic(),
        )
        assert replay.status == "succeeded"
        assert replay.output == row.replay_body
        assert replay.output


class BlockingSecondReservation:
    def __init__(self) -> None:
        self.delegate: PostgresLedger | None = None
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def reserve(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        self.calls += 1
        result = await self.delegate.reserve(**kwargs)
        if self.calls == 2:
            self.started.set()
            await self.release.wait()
        return result

    async def settle(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.settle(**kwargs)

    async def void(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.void(**kwargs)


class FailFirstAdapter:
    def __init__(self) -> None:
        self.strong_calls = 0

    async def generate(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        if endpoint.id == "low-cost-a":
            raise ProviderFailure("rate_limited", "limited", retryable=True)
        self.strong_calls += 1
        raise AssertionError("second provider should not dispatch during this cancellation")

    def stream(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        raise AssertionError("streaming was not expected")


@pytest.mark.asyncio
async def test_cancellation_during_second_reservation_tracks_second_attempt() -> None:
    ledger = BlockingSecondReservation()
    provider = FailFirstAdapter()
    async with make_harness(provider=provider, ledger=ledger) as harness:
        ledger.delegate = PostgresLedger(harness.sessions)
        task = asyncio.create_task(
            harness.service.generate(
                auth=direct_auth(),
                payload=GenerateRequest.model_validate(body()),
                idempotency_key="cancel-second-reservation",
                correlation_id="corr-cancel-second-reservation",
                trace_id="trace-cancel-second-reservation",
                admission_started=time.monotonic(),
            )
        )
        await ledger.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        ledger.release.set()
        row = await harness.store.get_request_by_idempotency("tenant-dev", "cancel-second-reservation")
        assert row is not None
        assert [attempt.outcome for attempt in row.attempts] == [
            "rate_limited",
            "reconciliation_required",
        ]
        assert row.attempts[1].reservation is not None
        assert row.attempts[1].reservation.state == "held"
        reserved = sum(
            (attempt.reservation.reserved_usd for attempt in row.attempts if attempt.reservation),
            Decimal(0),
        )
        assert Decimal(row.decision_document["usage"]["estimated_reserved_usd"]) == reserved
        assert provider.strong_calls == 0


class MetadataStreamAdapter:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls = 0

    async def generate(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        raise AssertionError("non-streaming dispatch was not expected")

    def stream(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        self.calls += 1
        return self._stream()

    async def _stream(self) -> Any:
        if self.mode == "length":
            yield ProviderChunk(
                text="finite",
                usage=Usage(input_tokens=2, output_tokens=3),
                finish_reason="length",
            )
            return
        yield ProviderChunk(text="partial")
        raise ProviderFailure(
            "budget_store_unavailable",
            "ledger unavailable",
            retryable=False,
            usage=Usage(input_tokens=2, output_tokens=1),
        )


@pytest.mark.asyncio
async def test_replay_preserves_finish_reason_and_terminal_metadata() -> None:
    for mode, terminal in (("length", "done"), ("interrupted", "interrupted")):
        provider = MetadataStreamAdapter(mode)
        async with make_harness(provider=provider) as harness:
            async with harness.client() as client:
                first = await post_generate(client, body(stream=True), f"metadata-{mode}")
                first_events = sse_events(first.text)
                replay = await post_generate(client, body(stream=True), f"metadata-{mode}")
                replay_events = sse_events(replay.text)
                assert first_events[-1][0] == replay_events[-1][0] == terminal
                if mode == "length":
                    assert first_events[-1][1]["finish_reason"] == "length"
                    assert replay_events[-1][1]["finish_reason"] == "length"
                    assert replay_events[-1][1]["usage"] == first_events[-1][1]["usage"]
                else:
                    assert first_events[-1][1]["error"]["code"] == "budget_store_unavailable"
                    assert replay_events[-1][1]["error"]["code"] == "budget_store_unavailable"
                    assert replay_events[-1][1]["usage"] == first_events[-1][1]["usage"]
            assert provider.calls == 1


class EmptyThenStallStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> Any:
        yield b'event: token\ndata: {"text":""}\n\n'
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_empty_token_does_not_stop_first_token_deadline() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=EmptyThenStallStream(),
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = HTTPProviderAdapter("http://simulator", client=http_client)
    endpoint = EndpointSpec(id="low-cost-a", provider="simulator", model="model")
    request = GenerateRequest(policy="faq-public", input="hello", stream=True)
    started = time.monotonic()
    try:
        with pytest.raises(ProviderFailure) as caught:
            async for _ in adapter.stream(endpoint, request, timeout_ms=30):
                pass
        assert caught.value.code == "timeout"
        assert time.monotonic() - started < 0.5
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_stream_cancellation_during_health_preserves_length_replay() -> None:
    health = BlockingHealth()
    provider = MetadataStreamAdapter("length")
    async with make_harness(provider=provider, health=health) as harness:
        events: list[str] = []

        async def consume() -> None:
            async for event in harness.service.stream_generate(
                auth=direct_auth(),
                payload=GenerateRequest.model_validate(body(stream=True)),
                idempotency_key="cancel-health-stream",
                correlation_id="corr-cancel-health-stream",
                trace_id="trace-cancel-health-stream",
                admission_started=time.monotonic(),
            ):
                events.append(event)

        task = asyncio.create_task(consume())
        await health.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        health.release.set()
        row = await harness.store.get_request_by_idempotency("tenant-dev", "cancel-health-stream")
        assert row is not None and row.status == "succeeded"
        assert row.attempts[0].outcome == "succeeded"
        replay_events = [event async for event in harness.service._replay_stream(row)]
        parsed = sse_events("".join(replay_events))
        assert parsed[-1][0] == "done"
        assert parsed[-1][1]["finish_reason"] == "length"
        assert parsed[-1][1]["usage"] is not None


class BlockingSettlement:
    def __init__(self) -> None:
        self.delegate: PostgresLedger | None = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def reserve(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.reserve(**kwargs)

    async def void(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        return await self.delegate.void(**kwargs)

    async def settle(self, **kwargs: Any) -> Any:
        assert self.delegate is not None
        result = await self.delegate.settle(**kwargs)
        self.started.set()
        await self.release.wait()
        return result


@pytest.mark.asyncio
async def test_cancellation_after_settlement_commit_reconciles_persisted_usage() -> None:
    ledger = BlockingSettlement()
    async with make_harness(ledger=ledger) as harness:
        ledger.delegate = PostgresLedger(harness.sessions)
        task = asyncio.create_task(
            harness.service.generate(
                auth=direct_auth(),
                payload=GenerateRequest.model_validate(body()),
                idempotency_key="cancel-after-settlement",
                correlation_id="corr-cancel-after-settlement",
                trace_id="trace-cancel-after-settlement",
                admission_started=time.monotonic(),
            )
        )
        await ledger.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        ledger.release.set()
        row = await harness.store.get_request_by_idempotency("tenant-dev", "cancel-after-settlement")
        assert row is not None
        attempt = row.attempts[0]
        assert attempt.outcome == "reconciliation_required"
        assert attempt.reservation is not None
        assert attempt.reservation.state == "settled"
        usage = row.decision_document["usage"]
        assert Decimal(usage["settled_usd"]) == attempt.reservation.settled_usd
        assert usage["input_tokens"] == attempt.input_tokens
        assert usage["output_tokens"] == attempt.output_tokens


class OverUsageStreamAdapter:
    async def generate(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        raise AssertionError("non-streaming dispatch was not expected")

    def stream(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        return self._stream()

    async def _stream(self) -> Any:
        yield ProviderChunk(text="visible")
        yield ProviderChunk(
            usage=Usage(input_tokens=1_000_000, output_tokens=1_000_000),
            finish_reason="stop",
        )


@pytest.mark.asyncio
async def test_post_output_reconciliation_cancellation_remains_interrupted() -> None:
    async with make_harness(provider=OverUsageStreamAdapter()) as harness:
        original = harness.store.record_attempt
        started = asyncio.Event()
        release = asyncio.Event()

        async def block_reconciliation_write(**kwargs: Any) -> Any:
            result = await original(**kwargs)
            if kwargs.get("outcome") == "reconciliation_required":
                started.set()
                await release.wait()
            return result

        harness.store.record_attempt = block_reconciliation_write
        # Consume in a separate task so cancellation occurs after the token and
        # after the reconciliation_required attempt write has committed.
        async def consume() -> None:
            async for _ in harness.service.stream_generate(
                auth=direct_auth(),
                payload=GenerateRequest.model_validate(body(stream=True)),
                idempotency_key="cancel-visible-reconciliation",
                correlation_id="corr-cancel-visible-reconciliation",
                trace_id="trace-cancel-visible-reconciliation",
                admission_started=time.monotonic(),
            ):
                pass

        task = asyncio.create_task(consume())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        row = await harness.store.get_request_by_idempotency(
            "tenant-dev", "cancel-visible-reconciliation"
        )
        assert row is not None
        assert row.status == "interrupted"
        replay = [event async for event in harness.service._replay_stream(row)]
        parsed = sse_events("".join(replay))
        assert parsed[-1][0] == "interrupted"
        assert parsed[-1][1]["error"]["code"] == row.decision_document["terminal_code"]
