from __future__ import annotations

import time
from collections.abc import AsyncIterator

import httpx
import pytest

from gateway.contracts import (
    EndpointSpec,
    GenerateRequest,
    ProviderChunk,
    ProviderFailure,
    ProviderResult,
    Usage,
)
from gateway.providers import (
    HTTPProviderAdapter,
    LowCostAAdapter,
    PrivateCAdapter,
    SimulatorAdapter,
    SimulatorScenario,
    StrongBAdapter,
)
from simulator.main import create_app


def endpoint(endpoint_id: str = "low-cost-a") -> EndpointSpec:
    return EndpointSpec(
        id=endpoint_id,
        provider="simulator",
        model=f"{endpoint_id}-model",
    )


def request(text: str = "hello deterministic world") -> GenerateRequest:
    return GenerateRequest(policy="test", input=text, max_output_tokens=16)


async def collect(chunks: AsyncIterator[ProviderChunk]) -> list[ProviderChunk]:
    return [chunk async for chunk in chunks]


@pytest.mark.asyncio
async def test_deterministic_text_usage_and_stream_agree() -> None:
    adapter = SimulatorAdapter()
    result = await adapter.generate(endpoint(), request(), timeout_ms=1000)

    assert result == ProviderResult(
        text="[low-cost-a] hello deterministic world",
        usage=Usage(input_tokens=3, output_tokens=4),
        finish_reason="stop",
    )

    chunks = await collect(adapter.stream(endpoint(), request(), timeout_ms=1000))
    assert "".join(chunk.text for chunk in chunks) == result.text
    assert chunks[-1].usage == result.usage
    assert chunks[-1].finish_reason == "stop"
    assert all(chunk.finish_reason is None for chunk in chunks[:-1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_type", "endpoint_id"),
    [
        (LowCostAAdapter, "low-cost-a"),
        (StrongBAdapter, "strong-b"),
        (PrivateCAdapter, "private-c"),
    ],
)
async def test_endpoint_specific_adapters(
    adapter_type: type[SimulatorAdapter], endpoint_id: str
) -> None:
    result = await adapter_type().generate(endpoint(endpoint_id), request(), 1000)
    assert result.text.startswith(f"[{endpoint_id}] ")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("rate_limited", "rate_limited"),
        ("server_error", "provider_unavailable"),
        ("timeout", "timeout"),
    ],
)
async def test_pre_stream_failures_are_classified_without_retry(
    failure: str, code: str
) -> None:
    scenario = SimulatorScenario(
        failure=failure,  # type: ignore[arg-type]
        status_code=503,
        retry_after_ms=275 if failure == "rate_limited" else None,
    )
    adapter = LowCostAAdapter(scenario)

    with pytest.raises(ProviderFailure) as caught:
        await adapter.generate(endpoint(), request(), timeout_ms=1000)

    assert caught.value.code == code
    assert caught.value.retryable is True
    assert caught.value.retry_after_ms == scenario.retry_after_ms


@pytest.mark.asyncio
async def test_pre_first_token_stream_failure_yields_no_chunks() -> None:
    adapter = SimulatorAdapter(
        {
            "low-cost-a": SimulatorScenario(
                failure="rate_limited", retry_after_ms=400
            )
        }
    )
    stream = adapter.stream(endpoint(), request(), timeout_ms=1000)

    with pytest.raises(ProviderFailure) as caught:
        await anext(stream)

    assert caught.value.code == "rate_limited"
    assert caught.value.retry_after_ms == 400
    assert caught.value.retryable is True


@pytest.mark.asyncio
async def test_mid_stream_disconnect_follows_visible_output_and_has_no_done() -> None:
    adapter = SimulatorAdapter(
        {
            "low-cost-a": SimulatorScenario(
                chunks=("visible ", "second completion"),
                disconnect_after_chunks=1,
            )
        }
    )
    stream = adapter.stream(endpoint(), request(), timeout_ms=1000)

    first = await anext(stream)
    assert first == ProviderChunk(text="visible ")
    with pytest.raises(ProviderFailure) as caught:
        await anext(stream)

    assert caught.value.code == "provider_disconnected"
    assert caught.value.retryable is False
    assert caught.value.usage == Usage(input_tokens=3, output_tokens=1)
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.asyncio
async def test_missing_usage_is_preserved_on_success_and_failure() -> None:
    scenario = SimulatorScenario(missing_usage=True)
    adapter = SimulatorAdapter({"low-cost-a": scenario})
    result = await adapter.generate(endpoint(), request(), 1000)
    assert result.usage is None
    chunks = await collect(adapter.stream(endpoint(), request(), 1000))
    assert chunks[-1].usage is None
    assert chunks[-1].finish_reason == "stop"

    interrupted = SimulatorAdapter(
        {
            "low-cost-a": SimulatorScenario(
                chunks=("visible",),
                disconnect_after_chunks=1,
                missing_usage=True,
            )
        }
    )
    stream = interrupted.stream(endpoint(), request(), 1000)
    await anext(stream)
    with pytest.raises(ProviderFailure) as caught:
        await anext(stream)
    assert caught.value.usage is None


@pytest.mark.asyncio
async def test_supplied_timeout_budget_interrupts_configured_latency() -> None:
    adapter = SimulatorAdapter(
        {"low-cost-a": SimulatorScenario(latency_ms=150)}
    )
    started = time.monotonic()
    with pytest.raises(ProviderFailure) as caught:
        await adapter.generate(endpoint(), request(), timeout_ms=5)
    elapsed = time.monotonic() - started

    assert caught.value.code == "timeout"
    assert caught.value.retryable is True
    assert elapsed < 0.1

    stream = adapter.stream(endpoint(), request(), timeout_ms=5)
    with pytest.raises(ProviderFailure) as caught:
        await anext(stream)
    assert caught.value.code == "timeout"


class CountingAdapter(SimulatorAdapter):
    def __init__(self, scenario: SimulatorScenario) -> None:
        super().__init__({"low-cost-a": scenario})
        self.generate_calls = 0
        self.stream_calls = 0

    async def _generate_once(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> ProviderResult:
        self.generate_calls += 1
        return await super()._generate_once(endpoint, request, timeout_ms)

    async def _stream_once(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> AsyncIterator[ProviderChunk]:
        self.stream_calls += 1
        async for chunk in super()._stream_once(endpoint, request, timeout_ms):
            yield chunk


@pytest.mark.asyncio
async def test_adapters_never_implicitly_retry() -> None:
    generate_adapter = CountingAdapter(SimulatorScenario(failure="server_error"))
    with pytest.raises(ProviderFailure):
        await generate_adapter.generate(endpoint(), request(), 1000)
    assert generate_adapter.generate_calls == 1

    stream_adapter = CountingAdapter(SimulatorScenario(failure="rate_limited"))
    with pytest.raises(ProviderFailure):
        await collect(stream_adapter.stream(endpoint(), request(), 1000))
    assert stream_adapter.stream_calls == 1


@pytest.mark.asyncio
async def test_scenarios_are_isolated_by_endpoint_and_adapter_instance() -> None:
    configured = {
        "low-cost-a": SimulatorScenario(failure="rate_limited"),
        "strong-b": SimulatorScenario(failure="server_error"),
    }
    failing = SimulatorAdapter(configured)
    healthy = SimulatorAdapter()
    configured["low-cost-a"] = SimulatorScenario()

    with pytest.raises(ProviderFailure):
        await failing.generate(endpoint("low-cost-a"), request(), 1000)
    with pytest.raises(ProviderFailure):
        await failing.generate(endpoint("strong-b"), request(), 1000)
    assert (await failing.generate(endpoint("private-c"), request(), 1000)).text
    assert (await healthy.generate(endpoint("low-cost-a"), request(), 1000)).text


@pytest.mark.asyncio
async def test_http_adapter_preserves_results_errors_and_retry_after() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://simulator"
    ) as client:
        healthy = HTTPProviderAdapter("http://simulator", client=client)
        limited = HTTPProviderAdapter(
            "http://simulator",
            scenarios={
                "low-cost-a": SimulatorScenario(
                    failure="rate_limited", retry_after_ms=1250
                )
            },
            client=client,
        )

        result = await healthy.generate(endpoint(), request(), 1000)
        assert result.text == "[low-cost-a] hello deterministic world"
        assert result.usage == Usage(input_tokens=3, output_tokens=4)

        with pytest.raises(ProviderFailure) as caught:
            await limited.generate(endpoint(), request(), 1000)
        assert caught.value.code == "rate_limited"
        assert caught.value.retry_after_ms == 1250
        assert caught.value.retryable is True

        # The failing adapter's scenario did not leak into the healthy one.
        assert (await healthy.generate(endpoint(), request(), 1000)).text


@pytest.mark.asyncio
async def test_http_stream_raises_after_visible_chunks_without_second_completion() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://simulator"
    ) as client:
        adapter = HTTPProviderAdapter(
            "http://simulator",
            scenarios={
                "low-cost-a": SimulatorScenario(
                    chunks=("visible ", "must not appear"),
                    disconnect_after_chunks=1,
                )
            },
            client=client,
        )
        stream = adapter.stream(endpoint(), request(), 1000)

        assert (await anext(stream)).text == "visible "
        with pytest.raises(ProviderFailure) as caught:
            await anext(stream)
        assert caught.value.code == "provider_disconnected"
        assert caught.value.retryable is False
        with pytest.raises(StopAsyncIteration):
            await anext(stream)


@pytest.mark.asyncio
async def test_http_adapter_honors_timeout_budget() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://simulator"
    ) as client:
        adapter = HTTPProviderAdapter(
            "http://simulator",
            scenarios={"low-cost-a": SimulatorScenario(latency_ms=150)},
            client=client,
        )
        with pytest.raises(ProviderFailure) as caught:
            await adapter.generate(endpoint(), request(), timeout_ms=5)
        assert caught.value.code == "timeout"
        assert caught.value.retryable is True
