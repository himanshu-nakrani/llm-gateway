"""Real ASGI 2.3 client-disconnect coverage for streaming cleanup."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from gateway.contracts import DataClass, GenerateRequest, ProviderChunk
from gateway.security import AuthContext
from gateway.services.health import HealthDecision, HealthSnapshot
from test_api import GENERATE_KEY, body, make_harness


class DisconnectStreamAdapter:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        raise AssertionError("non-streaming dispatch was not expected")

    def stream(self, endpoint: Any, request: Any, timeout_ms: int) -> Any:
        self.calls += 1
        return self._stream()

    async def _stream(self) -> Any:
        yield ProviderChunk(text="visible")
        await asyncio.Event().wait()


class TrackingHealth:
    def __init__(self) -> None:
        self.released = asyncio.Event()

    async def snapshot(self, endpoint_id: str) -> HealthSnapshot:
        return HealthSnapshot(endpoint_id=endpoint_id, rolling_ttft_ms=1)

    async def acquire(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> HealthDecision:
        return HealthDecision(endpoint_id=endpoint_id, allowed=True, half_open=True)

    async def release_probe(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> None:
        # Include a checkpoint: repeated AnyIO cancellation must not interrupt
        # the shielded probe-release critical section.
        await asyncio.sleep(0)
        self.released.set()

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


async def drive_disconnect(app: Any, payload: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Drive an actual ASGI 2.3 response and disconnect after its first token."""

    encoded = json.dumps(payload).encode("utf-8")
    disconnect = asyncio.Event()
    request_delivered = False
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": encoded, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)
        if message["type"] == "http.response.body" and b'"text":"visible"' in message.get("body", b""):
            disconnect.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/generate",
        "raw_path": b"/v1/generate",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(encoded)).encode("ascii")),
            (b"authorization", f"Bearer {GENERATE_KEY}".encode("ascii")),
            (b"idempotency-key", key.encode("ascii")),
        ],
        "client": ("127.0.0.1", 123),
        "server": ("127.0.0.1", 80),
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    return messages


@pytest.mark.asyncio
async def test_asgi_23_disconnect_shields_probe_and_ledger_cleanup() -> None:
    health = TrackingHealth()
    provider = DisconnectStreamAdapter()
    async with make_harness(provider=provider, health=health) as harness:
        key = "asgi-23-disconnect"
        messages = await drive_disconnect(harness.app, body(stream=True), key)
        assert any(
            message["type"] == "http.response.body"
            and b'"text":"visible"' in message.get("body", b"")
            for message in messages
        )
        row = await harness.store.get_request_by_idempotency("tenant-dev", key)
        assert row is not None
        assert row.status == "interrupted"
        assert row.attempts[0].outcome == "reconciliation_required"
        assert row.attempts[0].reservation is not None
        assert row.attempts[0].reservation.state == "held"
        assert health.released.is_set()

        async def replay() -> list[str]:
            return [
                event
                async for event in harness.service.stream_generate(
                    auth=AuthContext(
                        tenant_id="tenant-dev",
                        key_id="key-dev-generate",
                        scopes=frozenset({"generate"}),
                        data_class=DataClass.PUBLIC,
                    ),
                    payload=GenerateRequest.model_validate(body(stream=True)),
                    idempotency_key=key,
                    correlation_id="corr-asgi-replay",
                    trace_id="trace-asgi-replay",
                )
            ]

        events = await asyncio.wait_for(replay(), timeout=1)
        assert "event: interrupted" in events[-1]
        assert provider.calls == 1


@pytest.mark.asyncio
async def test_asgi_23_disconnect_during_admission_after_headers() -> None:
    provider = DisconnectStreamAdapter()
    async with make_harness(provider=provider) as harness:
        original = harness.store.get_endpoint_facts
        admission_started = asyncio.Event()
        release_admission = asyncio.Event()

        async def blocked_facts(*args: Any, **kwargs: Any) -> Any:
            admission_started.set()
            await release_admission.wait()
            return await original(*args, **kwargs)

        harness.store.get_endpoint_facts = blocked_facts
        payload = body(stream=True)
        encoded = json.dumps(payload).encode("utf-8")
        disconnect = asyncio.Event()
        response_started = asyncio.Event()
        request_delivered = False
        messages: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            nonlocal request_delivered
            if not request_delivered:
                request_delivered = True
                return {"type": "http.request", "body": encoded, "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)
            if message["type"] == "http.response.start":
                response_started.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/generate",
            "raw_path": b"/v1/generate",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"test"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(encoded)).encode("ascii")),
                (b"authorization", f"Bearer {GENERATE_KEY}".encode("ascii")),
                (b"idempotency-key", b"admission-header-disconnect"),
            ],
            "client": ("127.0.0.1", 123),
            "server": ("127.0.0.1", 80),
        }
        app_task = asyncio.create_task(harness.app(scope, receive, send))
        try:
            await admission_started.wait()
            await asyncio.wait_for(response_started.wait(), timeout=1)
            disconnect.set()
            await asyncio.wait_for(app_task, timeout=2)
        finally:
            release_admission.set()
            if not app_task.done():
                app_task.cancel()
                await asyncio.gather(app_task, return_exceptions=True)

        assert any(message["type"] == "http.response.start" for message in messages)
        row = await harness.store.get_request_by_idempotency(
            "tenant-dev", "admission-header-disconnect"
        )
        assert row is not None
        assert row.status == "failed"
        assert row.failure_code == "cancelled"
        assert not row.attempts
        assert provider.calls == 0
