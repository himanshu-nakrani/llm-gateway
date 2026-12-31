"""HTTP transport for the local provider simulator."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import asdict
from datetime import timezone
from email.utils import parsedate_to_datetime
from types import MappingProxyType
from typing import Any, NoReturn
from urllib.parse import quote

import httpx

from gateway.contracts import (
    EndpointSpec,
    GenerateRequest,
    ProviderChunk,
    ProviderFailure,
    ProviderResult,
    Usage,
)
from gateway.providers.simulator import SimulatorScenario

_DEFAULT_SCENARIO = SimulatorScenario()


def _timeout() -> ProviderFailure:
    return ProviderFailure(
        "timeout",
        "provider exceeded the supplied timeout budget",
        retryable=True,
    )


def _invalid_response(
    message: str,
    *,
    retryable: bool = False,
    status_code: int | None = None,
    explicit_rejection: bool = False,
) -> ProviderFailure:
    return ProviderFailure(
        "invalid_provider_response",
        message,
        retryable=retryable,
        status_code=status_code,
        explicit_rejection=explicit_rejection,
    )


def _parse_usage(
    value: Any,
    *,
    status_code: int | None = None,
    explicit_rejection: bool = False,
) -> Usage | None:
    if value is None:
        return None

    def invalid_usage() -> ProviderFailure:
        return _invalid_response(
            "provider returned invalid token usage",
            status_code=status_code,
            explicit_rejection=explicit_rejection,
        )

    if not isinstance(value, Mapping):
        raise invalid_usage()
    try:
        input_tokens = value["input_tokens"]
        output_tokens = value["output_tokens"]
    except KeyError:
        raise invalid_usage() from None
    counts = (input_tokens, output_tokens)
    if any(
        isinstance(count, bool) or not isinstance(count, int) or count < 0
        for count in counts
    ):
        raise invalid_usage()
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens)


def _failure_from_mapping(
    payload: Mapping[str, Any],
    *,
    fallback_code: str = "provider_unavailable",
    fallback_retryable: bool = True,
    retry_after_ms: int | None = None,
    status_code: int | None = None,
    explicit_rejection: bool = False,
) -> ProviderFailure:
    def invalid_error() -> ProviderFailure:
        return _invalid_response(
            "provider returned an invalid error payload",
            status_code=status_code,
            explicit_rejection=explicit_rejection,
        )

    if not isinstance(payload, Mapping):
        raise invalid_error()
    error = payload.get("error", payload)
    if not isinstance(error, Mapping):
        raise invalid_error()
    code = error.get("code", fallback_code)
    message = error.get("message", "provider request failed")
    retryable = error.get("retryable", fallback_retryable)
    if (
        not isinstance(code, str)
        or not isinstance(message, str)
        or not isinstance(retryable, bool)
    ):
        raise invalid_error()
    raw_retry_after = error.get("retry_after_ms", retry_after_ms)
    try:
        parsed_retry_after = (
            int(raw_retry_after) if raw_retry_after is not None else None
        )
    except (TypeError, ValueError):
        raise invalid_error() from None
    return ProviderFailure(
        code=code,
        message=message,
        retryable=retryable,
        retry_after_ms=parsed_retry_after,
        usage=_parse_usage(
            error.get("usage"),
            status_code=status_code,
            explicit_rejection=explicit_rejection,
        ),
        status_code=status_code,
        explicit_rejection=explicit_rejection,
    )


def _retry_after_header(response: httpx.Response) -> int | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except (ValueError, OverflowError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at is None:
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0, int((retry_at.timestamp() - time.time()) * 1000))
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    try:
        return int(seconds * 1000)
    except OverflowError:
        return None


class HTTPProviderAdapter:
    """Adapter that sends each call and its immutable scenario to the simulator.

    Args:
        base_url: Simulator origin, for example ``http://127.0.0.1:8001``.
        scenarios: Optional per-endpoint scenarios copied into this instance.
            They are sent explicitly with each request; the server stores no
            scenario state.
        client: Optional caller-owned :class:`httpx.AsyncClient`. If omitted,
            the adapter creates a client with no independent timeout so the
            supplied first-token budget remains authoritative.

    Calls perform one HTTP dispatch and never retry.  ``aclose`` closes only a
    client created by the adapter, not an injected client.
    """

    def __init__(
        self,
        base_url: str,
        *,
        scenarios: Mapping[str, SimulatorScenario] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._scenarios = MappingProxyType(dict(scenarios or {}))
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=None)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _url(self, endpoint_id: str) -> str:
        endpoint = quote(endpoint_id, safe="")
        return f"{self._base_url}/v1/endpoints/{endpoint}/generate"

    def _payload(
        self,
        endpoint: EndpointSpec,
        request: GenerateRequest,
        timeout_ms: int,
        *,
        stream: bool,
    ) -> dict[str, Any]:
        scenario = self._scenarios.get(endpoint.id, _DEFAULT_SCENARIO)
        return {
            "endpoint": asdict(endpoint),
            "request": request.model_copy(update={"stream": stream}).model_dump(
                mode="json"
            ),
            "scenario": asdict(scenario),
            "timeout_ms": timeout_ms,
        }

    def _raise_response_error(self, response: httpx.Response) -> NoReturn:
        fallback_code = "provider_unavailable"
        fallback_retryable = True
        if response.status_code == 429:
            fallback_code = "rate_limited"
        elif 400 <= response.status_code < 500:
            fallback_code = "provider_error"
            fallback_retryable = False
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError):
            payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        raise _failure_from_mapping(
            payload,
            fallback_code=fallback_code,
            fallback_retryable=fallback_retryable,
            retry_after_ms=_retry_after_header(response),
            status_code=response.status_code,
            explicit_rejection=400 <= response.status_code < 500,
        )

    async def generate(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> ProviderResult:
        if timeout_ms <= 0:
            raise _timeout()
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                response = await self._client.post(
                    self._url(endpoint.id),
                    json=self._payload(
                        endpoint, request, timeout_ms, stream=False
                    ),
                )
                if response.status_code >= 400:
                    self._raise_response_error(response)
        except (TimeoutError, httpx.TimeoutException):
            raise _timeout() from None
        except httpx.HTTPError:
            # The request may have been accepted before the transport failed.
            # Treat a lost response as ambiguous, never as a zero-charge retry.
            raise ProviderFailure(
                "provider_disconnected",
                "provider HTTP response was lost",
                retryable=False,
            ) from None

        try:
            payload = response.json()
            if not isinstance(payload, Mapping):
                raise TypeError
            text = payload["text"]
            finish_reason = payload.get("finish_reason", "stop")
            if not isinstance(text, str) or not isinstance(finish_reason, str):
                raise TypeError
            return ProviderResult(
                text=text,
                usage=_parse_usage(payload.get("usage")),
                finish_reason=finish_reason,
                provider_request_id=payload.get("provider_request_id"),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise ProviderFailure(
                "invalid_provider_response",
                "provider returned an invalid success payload",
                retryable=False,
            ) from None

    def stream(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> AsyncIterator[ProviderChunk]:
        return self._stream_once(endpoint, request, timeout_ms)

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    async def _stream_once(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> AsyncIterator[ProviderChunk]:
        if timeout_ms <= 0:
            raise _timeout()
        deadline: float | None = time.monotonic() + timeout_ms / 1000
        emitted = False
        response: httpx.Response | None = None
        try:
            http_request = self._client.build_request(
                "POST",
                self._url(endpoint.id),
                json=self._payload(endpoint, request, timeout_ms, stream=True),
            )
            response = await asyncio.wait_for(
                self._client.send(http_request, stream=True),
                self._remaining(deadline),
            )
            if response.status_code >= 400:
                await asyncio.wait_for(
                    response.aread(), self._remaining(deadline)
                )
                self._raise_response_error(response)

            event_name = "message"
            data_lines: list[str] = []
            lines = response.aiter_lines()
            while True:
                try:
                    if deadline is None:
                        line = await anext(lines)
                    else:
                        line = await asyncio.wait_for(
                            anext(lines), self._remaining(deadline)
                        )
                except StopAsyncIteration:
                    break

                if not line:
                    if not data_lines:
                        event_name = "message"
                        continue
                    raw_data = "\n".join(data_lines)
                    data_lines = []
                    current_event = event_name
                    event_name = "message"
                    try:
                        payload = json.loads(raw_data)
                    except json.JSONDecodeError:
                        raise _invalid_response(
                            "provider returned invalid stream data",
                            retryable=not emitted,
                        ) from None
                    if not isinstance(payload, Mapping):
                        raise _invalid_response(
                            "provider returned an invalid stream payload"
                        )

                    if current_event == "token":
                        text = payload.get("text")
                        if not isinstance(text, str):
                            raise _invalid_response(
                                "provider returned an invalid token event"
                            )
                        if text:
                            # Only visible output stops the first-token clock.
                            # Empty keepalives must not permit an endless stall.
                            deadline = None
                            emitted = True
                        yield ProviderChunk(text=text)
                    elif current_event == "done":
                        finish_reason = payload.get("finish_reason", "stop")
                        if not isinstance(finish_reason, str):
                            raise _invalid_response(
                                "provider returned an invalid done event"
                            )
                        deadline = None
                        yield ProviderChunk(
                            usage=_parse_usage(payload.get("usage")),
                            finish_reason=finish_reason,
                        )
                        return
                    elif current_event in ("error", "interrupted"):
                        raise _failure_from_mapping(
                            payload,
                            fallback_code=(
                                "provider_disconnected"
                                if current_event == "interrupted"
                                else "provider_unavailable"
                            ),
                            fallback_retryable=not emitted,
                        )
                    continue

                if line.startswith("event:"):
                    event_name = line.removeprefix("event:").strip()
                elif line.startswith("data:"):
                    data_lines.append(line.removeprefix("data:").lstrip())

            if emitted:
                raise ProviderFailure(
                    "provider_disconnected",
                    "provider stream ended without a terminal event",
                    retryable=False,
                )
            raise ProviderFailure(
                "provider_disconnected",
                "provider stream ended before a terminal event",
                retryable=False,
            )
        except (TimeoutError, httpx.TimeoutException):
            raise _timeout() from None
        except httpx.HTTPError:
            raise ProviderFailure(
                "provider_disconnected",
                "provider HTTP stream response was lost",
                retryable=False,
            ) from None
        finally:
            if response is not None:
                await response.aclose()


__all__ = ["HTTPProviderAdapter"]
