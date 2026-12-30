"""Deterministic, explicitly configured provider simulators.

Scenarios belong to an adapter instance and are keyed by endpoint ID.  The
scenario and its chunk sequence are immutable; constructing an adapter copies
the supplied mapping so callers cannot mutate live failure configuration.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import ClassVar, Literal

from gateway.contracts import (
    EndpointSpec,
    GenerateRequest,
    ProviderChunk,
    ProviderFailure,
    ProviderResult,
    Usage,
)

FailureKind = Literal["timeout", "rate_limited", "server_error"]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class SimulatorScenario:
    """Failure and timing configuration for one endpoint and adapter instance.

    ``latency_ms`` is the pre-first-token delay.  ``chunk_interval_ms`` is the
    delay between visible stream chunks and is not part of the first-token
    budget.  Explicit ``chunks`` are emitted verbatim; otherwise deterministic
    chunks are derived from the endpoint and request.  A disconnect count is
    measured in non-empty chunks and must be at least one.
    """

    latency_ms: float = 0
    chunk_interval_ms: float = 0
    chunks: tuple[str, ...] | None = None
    failure: FailureKind | None = None
    status_code: int = 500
    retry_after_ms: int | None = None
    missing_usage: bool = False
    disconnect_after_chunks: int | None = None

    def __post_init__(self) -> None:
        if self.latency_ms < 0 or self.chunk_interval_ms < 0:
            raise ValueError("simulator latencies cannot be negative")
        if self.failure not in (None, "timeout", "rate_limited", "server_error"):
            raise ValueError("unknown simulator failure")
        if not 500 <= self.status_code <= 599:
            raise ValueError("status_code must be a 5xx status")
        if self.retry_after_ms is not None and self.retry_after_ms < 0:
            raise ValueError("retry_after_ms cannot be negative")
        if self.disconnect_after_chunks is not None and self.disconnect_after_chunks < 1:
            raise ValueError("disconnect_after_chunks must be at least one")
        if self.chunks is not None:
            object.__setattr__(self, "chunks", tuple(self.chunks))
            if self.disconnect_after_chunks is not None and not any(self.chunks):
                raise ValueError("a disconnect scenario needs visible output")


_DEFAULT_SCENARIO = SimulatorScenario()


def _token_count(text: str) -> int:
    """Return the simulator's stable whitespace-delimited token count."""

    return len(text.split())


def _default_chunks(endpoint: EndpointSpec, request: GenerateRequest) -> tuple[str, ...]:
    words = f"[{endpoint.id}] {request.input}".split()
    words = words[: request.max_output_tokens]
    if len(words) <= 1:
        return (" ".join(words),)
    midpoint = (len(words) + 1) // 2
    return (" ".join(words[:midpoint]), " " + " ".join(words[midpoint:]))


def _usage(request: GenerateRequest, text: str) -> Usage:
    return Usage(input_tokens=_token_count(request.input), output_tokens=_token_count(text))


def _timeout() -> ProviderFailure:
    return ProviderFailure(
        "timeout",
        "provider exceeded the supplied timeout budget",
        retryable=True,
    )


class SimulatorAdapter:
    """In-process :class:`ProviderAdapter` with per-endpoint scenarios.

    Args:
        scenarios: Immutable scenario values keyed by endpoint ID. Unknown
            endpoints use the default successful scenario.
        sleep: Optional async sleep function, expressed in seconds, for tests.

    The adapter performs exactly one dispatch per method call.  In particular,
    ``generate`` and ``stream`` contain no retry or fallback loops.
    """

    def __init__(
        self,
        scenarios: Mapping[str, SimulatorScenario] | None = None,
        *,
        sleep: Sleep | None = None,
    ) -> None:
        self._scenarios = MappingProxyType(dict(scenarios or {}))
        self._sleep = sleep or asyncio.sleep

    def _scenario_for(self, endpoint: EndpointSpec) -> SimulatorScenario:
        return self._scenarios.get(endpoint.id, _DEFAULT_SCENARIO)

    async def _delay(self, latency_ms: float, timeout_ms: int | None = None) -> None:
        if timeout_ms is not None and timeout_ms <= 0:
            raise _timeout()
        if latency_ms <= 0:
            return
        try:
            if timeout_ms is None:
                await self._sleep(latency_ms / 1000)
            else:
                async with asyncio.timeout(timeout_ms / 1000):
                    await self._sleep(latency_ms / 1000)
        except TimeoutError:
            raise _timeout() from None

    async def _before_first_token(
        self, scenario: SimulatorScenario, timeout_ms: int
    ) -> None:
        await self._delay(scenario.latency_ms, timeout_ms)
        if scenario.failure is None:
            return
        if scenario.failure == "timeout":
            raise _timeout()
        if scenario.failure == "rate_limited":
            raise ProviderFailure(
                "rate_limited",
                "provider rate limit exceeded",
                retryable=True,
                retry_after_ms=scenario.retry_after_ms,
            )
        raise ProviderFailure(
            "provider_unavailable",
            f"provider returned HTTP {scenario.status_code}",
            retryable=True,
        )

    def _disconnect(
        self,
        request: GenerateRequest,
        scenario: SimulatorScenario,
        visible_text: str,
        *,
        retryable: bool,
    ) -> ProviderFailure:
        return ProviderFailure(
            "provider_disconnected",
            "provider disconnected before completing the response",
            retryable=retryable,
            usage=(
                None if scenario.missing_usage else _usage(request, visible_text)
            ),
        )

    async def generate(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> ProviderResult:
        return await self._generate_once(endpoint, request, timeout_ms)

    async def _generate_once(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> ProviderResult:
        scenario = self._scenario_for(endpoint)
        await self._before_first_token(scenario, timeout_ms)
        chunks = scenario.chunks
        if chunks is None:
            chunks = _default_chunks(endpoint, request)

        if scenario.disconnect_after_chunks is not None:
            visible = tuple(chunk for chunk in chunks if chunk)
            count = min(scenario.disconnect_after_chunks, len(visible))
            raise self._disconnect(
                request,
                scenario,
                "".join(visible[:count]),
                retryable=True,
            )

        text = "".join(chunks)
        return ProviderResult(
            text=text,
            usage=None if scenario.missing_usage else _usage(request, text),
            finish_reason="stop",
        )

    def stream(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> AsyncIterator[ProviderChunk]:
        return self._stream_once(endpoint, request, timeout_ms)

    async def _stream_once(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> AsyncIterator[ProviderChunk]:
        scenario = self._scenario_for(endpoint)
        await self._before_first_token(scenario, timeout_ms)
        chunks = scenario.chunks
        if chunks is None:
            chunks = _default_chunks(endpoint, request)
        visible = tuple(chunk for chunk in chunks if chunk)

        emitted = 0
        for chunk in visible:
            if (
                scenario.disconnect_after_chunks is not None
                and emitted >= scenario.disconnect_after_chunks
            ):
                raise self._disconnect(
                    request,
                    scenario,
                    "".join(visible[:emitted]),
                    retryable=False,
                )
            if emitted and scenario.chunk_interval_ms:
                await self._delay(scenario.chunk_interval_ms)
            yield ProviderChunk(text=chunk)
            emitted += 1

        if scenario.disconnect_after_chunks is not None:
            raise self._disconnect(
                request,
                scenario,
                "".join(visible[:emitted]),
                retryable=False,
            )

        text = "".join(visible)
        yield ProviderChunk(
            usage=None if scenario.missing_usage else _usage(request, text),
            finish_reason="stop",
        )


class _EndpointSimulatorAdapter(SimulatorAdapter):
    endpoint_id: ClassVar[str]

    def __init__(
        self,
        scenario: SimulatorScenario | None = None,
        *,
        sleep: Sleep | None = None,
    ) -> None:
        super().__init__(
            {self.endpoint_id: scenario or _DEFAULT_SCENARIO},
            sleep=sleep,
        )

    def _scenario_for(self, endpoint: EndpointSpec) -> SimulatorScenario:
        if endpoint.id != self.endpoint_id:
            raise ValueError(
                f"{type(self).__name__} only serves endpoint {self.endpoint_id!r}"
            )
        return super()._scenario_for(endpoint)


class LowCostAAdapter(_EndpointSimulatorAdapter):
    """Simulator adapter bound to ``low-cost-a``."""

    endpoint_id = "low-cost-a"


class StrongBAdapter(_EndpointSimulatorAdapter):
    """Simulator adapter bound to ``strong-b``."""

    endpoint_id = "strong-b"


class PrivateCAdapter(_EndpointSimulatorAdapter):
    """Simulator adapter bound to ``private-c``."""

    endpoint_id = "private-c"


__all__ = [
    "FailureKind",
    "LowCostAAdapter",
    "PrivateCAdapter",
    "SimulatorAdapter",
    "SimulatorScenario",
    "StrongBAdapter",
]
