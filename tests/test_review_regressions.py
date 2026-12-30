"""Focused reproductions for the independent integration review findings."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from gateway.contracts import (
    BudgetStoreUnavailable,
    DataClass,
    GenerateRequest,
    ProviderChunk,
    Usage,
)
from gateway.models import Request, Reservation
from gateway.providers import HTTPProviderAdapter, SimulatorAdapter, SimulatorScenario
from gateway.security import AuthContext
from gateway.services.health import InMemoryHealthStore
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
