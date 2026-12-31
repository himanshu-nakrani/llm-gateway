"""Regressions for probe and provider-stream resource ownership."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from gateway.contracts import ProviderChunk, Usage
from gateway.models import RoutePolicy
from gateway.services.health import (
    HealthDecision,
    HealthSnapshot,
    InMemoryHealthStore,
)
from test_api import body, make_harness, post_generate, sse_events
from test_asgi_disconnect import drive_disconnect
from test_review_regressions import Clock


class ExpireAfterAcquire:
    def __init__(self, delegate: InMemoryHealthStore, clock: Clock) -> None:
        self.delegate = delegate
        self.clock = clock

    async def snapshot(self, endpoint_id: str) -> HealthSnapshot:
        return await self.delegate.snapshot(endpoint_id)

    async def acquire(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> HealthDecision:
        decision = await self.delegate.acquire(endpoint_id, owner_id=owner_id)
        self.clock.advance(2.0)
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
    ) -> None:
        await self.delegate.record_success(endpoint_id, ttft_ms, owner_id=owner_id)

    async def record_provider_failure(
        self, endpoint_id: str, failure: Any, *, owner_id: str | None = None
    ) -> None:
        await self.delegate.record_provider_failure(
            endpoint_id, failure, owner_id=owner_id
        )


@pytest.mark.asyncio
async def test_deadline_after_probe_acquire_releases_owned_probe() -> None:
    clock = Clock()
    clock.now = 1_000.0
    delegate = InMemoryHealthStore(
        clock=clock, open_seconds=10.0, failure_threshold=1
    )
    await delegate.record_failure("low-cost-a", status_code=503)
    clock.advance(11.0)
    health = ExpireAfterAcquire(delegate, clock)

    async with make_harness(health=health) as harness:
        async with harness.sessions.begin() as session:
            policy = await session.get(RoutePolicy, ("faq-public", 1))
            assert policy is not None
            document = dict(policy.document)
            document["eligible_endpoints"] = ["low-cost-a"]
            document["data_class_rules"] = {
                **document["data_class_rules"],
                "public": ["low-cost-a"],
            }
            policy.document = document

        with (
            patch("gateway.api.routes.time", SimpleNamespace(monotonic=clock)),
            patch("gateway.services.gateway.time", SimpleNamespace(monotonic=clock)),
        ):
            async with harness.client() as client:
                response = await post_generate(
                    client, body(first_token_ms=1000), "probe-deadline-release"
                )
        assert response.status_code == 503, response.text
        row = await harness.store.get_request_by_idempotency(
            "tenant-dev", "probe-deadline-release"
        )
        assert row is not None
        assert row.attempts[0].reservation is not None
        assert row.attempts[0].reservation.state == "voided"
        decision = await delegate.acquire("low-cost-a", owner_id="next-owner")
        assert decision.allowed, decision


class TerminalTrackingAdapter:
    def __init__(self) -> None:
        self.closed = asyncio.Event()
        self.calls = 0

    async def generate(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        raise AssertionError("non-streaming dispatch was not expected")

    def stream(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        self.calls += 1
        return self._stream()

    async def _stream(self) -> Any:
        try:
            yield ProviderChunk(
                text="visible",
                usage=Usage(input_tokens=1, output_tokens=1),
                finish_reason="stop",
            )
        finally:
            self.closed.set()


class DisconnectTrackingAdapter(TerminalTrackingAdapter):
    async def _stream(self) -> Any:
        try:
            yield ProviderChunk(text="visible")
            await asyncio.Event().wait()
        finally:
            self.closed.set()


@pytest.mark.asyncio
async def test_terminal_chunk_closes_provider_iterator_before_done() -> None:
    provider = TerminalTrackingAdapter()
    async with make_harness(provider=provider) as harness:
        async with harness.client() as client:
            response = await post_generate(
                client, body(stream=True), "terminal-iterator-close"
            )
        assert response.status_code == 200, response.text
        assert sse_events(response.text)[-1][0] == "done"
        assert provider.closed.is_set()
        assert provider.calls == 1


@pytest.mark.asyncio
async def test_disconnect_closes_provider_iterator() -> None:
    provider = DisconnectTrackingAdapter()
    async with make_harness(provider=provider) as harness:
        await drive_disconnect(harness.app, body(stream=True), "disconnect-iterator-close")
        await asyncio.wait_for(provider.closed.wait(), timeout=5)
        assert provider.calls == 1
