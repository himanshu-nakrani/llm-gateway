"""HTTP provider metadata, timeout, and retry contract boundaries."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from test_domain import make_fact, make_policy

from gateway.api.errors import APIError
from gateway.config import Settings
from gateway.contracts import (
    CachePolicy,
    DataClass,
    EndpointSpec,
    GenerateRequest,
    ProviderFailure,
    Reservation,
)
from gateway.providers import HTTPProviderAdapter
from gateway.security import AuthContext
from gateway.services.cache import InMemoryCacheStore
from gateway.services.gateway import GatewayService
from gateway.services.health import InMemoryHealthStore


def endpoint() -> EndpointSpec:
    return EndpointSpec(id="low-cost-a", provider="simulator", model="test-model")


def request() -> GenerateRequest:
    return GenerateRequest(policy="test", input="hello", max_output_tokens=8)


def sse(event: str, payload: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def client_for(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://provider")


def adapter_for(client: httpx.AsyncClient) -> HTTPProviderAdapter:
    return HTTPProviderAdapter("http://provider", client=client)


async def invoke(adapter: HTTPProviderAdapter, surface: str) -> Any:
    if surface == "generate":
        return await adapter.generate(endpoint(), request(), 1000)
    return await anext(adapter.stream(endpoint(), request(), 1000))


def error_payload(**overrides: Any) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": "provider_unavailable",
        "message": "provider failed",
        "retryable": True,
    }
    error.update(overrides)
    return error


def error_response(surface: str, error: dict[str, Any]) -> httpx.Response:
    if surface == "generate":
        return httpx.Response(503, json={"error": error})
    return httpx.Response(200, text=sse("error", {"error": error}))


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["generate", "stream"])
@pytest.mark.parametrize(
    ("exception_type", "expected_code", "expected_retryable"),
    [
        (httpx.ConnectTimeout, "timeout", True),
        (httpx.ReadTimeout, "timeout", True),
        (httpx.ReadError, "provider_disconnected", False),
    ],
    ids=["pre-accept-timeout", "read-timeout", "lost-response"],
)
async def test_pre_first_token_timeouts_are_retryable_but_lost_response_is_not(
    surface: str,
    exception_type: type[httpx.TransportError],
    expected_code: str,
    expected_retryable: bool,
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise exception_type("transport failed", request=request)

    async with client_for(fail) as client:
        with pytest.raises(ProviderFailure) as caught:
            await invoke(adapter_for(client), surface)

    assert caught.value.code == expected_code
    assert caught.value.retryable is expected_retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["generate", "stream"])
@pytest.mark.parametrize(
    "failure",
    ["retryable-response", "connect-timeout", "read-timeout", "lost-response"],
)
async def test_adapter_never_implicitly_retries(surface: str, failure: str) -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if failure == "retryable-response":
            return error_response(surface, error_payload())
        exception_type = {
            "connect-timeout": httpx.ConnectTimeout,
            "read-timeout": httpx.ReadTimeout,
            "lost-response": httpx.ReadError,
        }[failure]
        raise exception_type("transport failed", request=request)

    async with client_for(respond) as client:
        with pytest.raises(ProviderFailure):
            await invoke(adapter_for(client), surface)

    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-008: success accepts invalid provider_request_id metadata",
    strict=True,
)
@pytest.mark.parametrize(
    "provider_request_id",
    [17, True, "x" * 257],
    ids=["integer", "boolean", "over-256-characters"],
)
async def test_success_rejects_invalid_provider_request_id(
    provider_request_id: Any,
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "text": "ok",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "provider_request_id": provider_request_id,
            },
        )

    async with client_for(respond) as client:
        with pytest.raises(ProviderFailure) as caught:
            await adapter_for(client).generate(endpoint(), request(), 1000)

    assert caught.value.code == "invalid_provider_response"
    assert caught.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_request_id", [None, "x" * 256], ids=["absent", "256-characters"])
async def test_success_accepts_optional_provider_request_id_at_length_boundary(
    provider_request_id: str | None,
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "ok", "provider_request_id": provider_request_id})

    async with client_for(respond) as client:
        result = await adapter_for(client).generate(endpoint(), request(), 1000)

    assert result.provider_request_id == provider_request_id


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["generate", "stream"])
@pytest.mark.parametrize(
    "retry_after_ms",
    [
        pytest.param(
            True,
            marks=pytest.mark.xfail(
                reason="PRODUCT-009: boolean retry_after_ms is accepted", strict=True
            ),
            id="true",
        ),
        pytest.param(
            False,
            marks=pytest.mark.xfail(
                reason="PRODUCT-009: boolean retry_after_ms is accepted", strict=True
            ),
            id="false",
        ),
        pytest.param(
            1.5,
            marks=pytest.mark.xfail(
                reason="PRODUCT-009: fractional retry_after_ms is accepted", strict=True
            ),
            id="fractional",
        ),
        pytest.param(
            -1,
            marks=pytest.mark.xfail(
                reason="PRODUCT-009: negative retry_after_ms is accepted", strict=True
            ),
            id="negative",
        ),
        pytest.param(
            "100",
            marks=pytest.mark.skip(
                reason="CONTRACT-DECISION: numeric-string retry_after_ms compatibility is unspecified"
            ),
            id="numeric-string",
        ),
    ],
)
async def test_error_rejects_non_integer_or_negative_retry_after_ms(
    surface: str, retry_after_ms: Any
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return error_response(surface, error_payload(retry_after_ms=retry_after_ms))

    async with client_for(respond) as client:
        with pytest.raises(ProviderFailure) as caught:
            await invoke(adapter_for(client), surface)

    assert caught.value.code == "invalid_provider_response"
    assert caught.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["generate", "stream"])
@pytest.mark.parametrize("retry_after_ms", [0, 2500], ids=["zero", "positive"])
async def test_error_preserves_non_negative_integer_retry_after_ms(
    surface: str, retry_after_ms: int
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return error_response(surface, error_payload(retry_after_ms=retry_after_ms))

    async with client_for(respond) as client:
        with pytest.raises(ProviderFailure) as caught:
            await invoke(adapter_for(client), surface)

    assert caught.value.code == "provider_unavailable"
    assert caught.value.retry_after_ms == retry_after_ms


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["generate", "stream"])
@pytest.mark.parametrize("field", ["code", "message"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(
            "",
            marks=pytest.mark.xfail(
                reason="PRODUCT-009: empty provider error code/message is accepted",
                strict=True,
            ),
            id="empty",
        ),
        pytest.param(None, id="null"),
        pytest.param(7, id="integer"),
    ],
)
async def test_error_rejects_empty_or_non_string_code_and_message(
    surface: str, field: str, value: Any
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return error_response(surface, error_payload(**{field: value}))

    async with client_for(respond) as client:
        with pytest.raises(ProviderFailure) as caught:
            await invoke(adapter_for(client), surface)

    assert caught.value.code == "invalid_provider_response"
    assert caught.value.retryable is False
    assert caught.value.status_code == (503 if surface == "generate" else None)


class RecordingStore:
    """Small in-memory store boundary for public GatewayService generate calls."""

    def __init__(self, policy: Any, fact: Any) -> None:
        self.policy = policy
        self.fact = fact
        self.attempts: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.exclusions: list[dict[str, Any]] = []

    async def resolve_policy(self, _name: str, _request_id: str) -> Any:
        return self.policy

    async def get_or_create_request(self, **_kwargs: Any) -> tuple[None, bool]:
        return None, True

    async def append_event(self, **kwargs: Any) -> None:
        self.events.append(kwargs)

    async def update_request(self, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace()

    async def get_endpoint_facts(self) -> dict[str, Any]:
        return {self.fact.endpoint.id: self.fact}

    async def record_attempt(self, **kwargs: Any) -> SimpleNamespace:
        self.attempts.append(kwargs)
        return SimpleNamespace()

    async def record_exclusion(self, **kwargs: Any) -> None:
        self.exclusions.append(kwargs)


class RecordingLedger:
    def __init__(self) -> None:
        self.reservations: dict[str, Reservation] = {}
        self.settle_calls = 0
        self.void_calls = 0

    async def reserve(self, **kwargs: Any) -> Reservation:
        reservation = Reservation(
            attempt_id=kwargs["attempt_id"],
            state="held",
            reserved_usd=kwargs["amount"],
            settled_usd=Decimal(0),
            price_version=kwargs["price_version"],
            budget_period=kwargs["period"],
        )
        self.reservations[kwargs["attempt_id"]] = reservation
        return reservation

    async def settle(self, **kwargs: Any) -> Reservation:
        self.settle_calls += 1
        previous = self.reservations[kwargs["attempt_id"]]
        reservation = Reservation(
            attempt_id=previous.attempt_id,
            state="settled",
            reserved_usd=previous.reserved_usd,
            settled_usd=kwargs["actual"],
            price_version=previous.price_version,
            budget_period=previous.budget_period,
        )
        self.reservations[previous.attempt_id] = reservation
        return reservation

    async def void(self, **kwargs: Any) -> Reservation:
        self.void_calls += 1
        previous = self.reservations[kwargs["attempt_id"]]
        reservation = Reservation(
            attempt_id=previous.attempt_id,
            state="voided",
            reserved_usd=previous.reserved_usd,
            settled_usd=Decimal(0),
            price_version=previous.price_version,
            budget_period=previous.budget_period,
        )
        self.reservations[previous.attempt_id] = reservation
        return reservation


class RecordingHealth(InMemoryHealthStore):
    def __init__(self) -> None:
        super().__init__()
        self.successes: list[str] = []
        self.failures: list[str] = []

    async def record_success(
        self,
        endpoint_id: str,
        ttft_ms: float | None = None,
        *,
        owner_id: str | None = None,
    ) -> Any:
        self.successes.append(endpoint_id)
        return await super().record_success(endpoint_id, ttft_ms, owner_id=owner_id)

    async def record_provider_failure(
        self,
        endpoint_id: str,
        failure: Any,
        *,
        owner_id: str | None = None,
    ) -> Any:
        self.failures.append(failure.code)
        return await super().record_provider_failure(endpoint_id, failure, owner_id=owner_id)


@asynccontextmanager
async def service_harness(
    handler: Any,
) -> AsyncIterator[
    tuple[
        GatewayService,
        RecordingStore,
        RecordingLedger,
        RecordingHealth,
        list[httpx.Request],
    ]
]:
    calls: list[httpx.Request] = []

    def counted(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    policy = make_policy(
        eligible_endpoints=["a"],
        quality_floors={"general": 0.0},
        retry_budget=0,
        cache=CachePolicy(enabled=False),
    )
    fact = make_fact("a", quality=1.0, input_price="1", output_price="1")
    store = RecordingStore(policy, fact)
    ledger = RecordingLedger()
    health = RecordingHealth()
    async with client_for(counted) as client:
        service = GatewayService(
            store=store,  # type: ignore[arg-type]
            ledger=ledger,
            cache=InMemoryCacheStore(),
            provider=adapter_for(client),
            settings=Settings(auto_migrate=False, seed_demo_data=False, quota_enabled=False),
            health=health,
            quota=None,
            sessions=object(),
        )
        yield service, store, ledger, health, calls


async def generate_through_service(service: GatewayService) -> Any:
    return await service.generate(
        auth=AuthContext(
            tenant_id="tenant-test",
            key_id="key-test",
            scopes=frozenset({"generate"}),
            data_class=DataClass.PUBLIC,
        ),
        payload=GenerateRequest(
            policy="faq-public",
            input="hello",
            max_output_tokens=8,
            first_token_ms=1000,
        ),
        idempotency_key=None,
        correlation_id="corr-test",
        trace_id="trace-test",
    )


@pytest.mark.asyncio
async def test_valid_provider_metadata_reaches_success_persistence_and_health() -> None:
    provider_request_id = "x" * 256

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "text": "ok",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "provider_request_id": provider_request_id,
            },
        )

    async with service_harness(respond) as (service, store, ledger, health, calls):
        response = await generate_through_service(service)

    assert response.status == "succeeded"
    assert response.output == "ok"
    assert store.attempts[-1]["outcome"] == "succeeded"
    assert store.attempts[-1]["provider_request_id"] == provider_request_id
    assert ledger.settle_calls == 1
    assert health.successes == ["a"]
    assert health.failures == []
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-008: invalid provider_request_id reaches settlement and health",
    strict=True,
)
async def test_invalid_provider_request_id_prevents_success_settlement_and_health() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "text": "ok",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "provider_request_id": "x" * 257,
            },
        )

    async with service_harness(respond) as (service, store, ledger, health, calls):
        with pytest.raises(APIError) as caught:
            await generate_through_service(service)

        assert caught.value.reasons == [{"endpoint": "a", "reason": "invalid_provider_response"}]
        assert store.attempts[-1]["outcome"] == "invalid_provider_response"
        assert ledger.settle_calls == 0
        assert health.successes == []
        assert health.failures == ["invalid_provider_response"]
        assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-009: malformed error metadata reaches persistence and health",
    strict=True,
)
async def test_malformed_error_metadata_is_classified_before_persistence_and_health() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": error_payload(retry_after_ms=True)})

    async with service_harness(respond) as (service, store, ledger, health, calls):
        with pytest.raises(APIError) as caught:
            await generate_through_service(service)

        assert store.attempts[-1]["outcome"] == "invalid_provider_response"
        assert health.failures == ["invalid_provider_response"]
        assert ledger.void_calls == 0
        assert caught.value.reasons == [{"endpoint": "a", "reason": "invalid_provider_response"}]
        assert len(calls) == 1
