from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from gateway.contracts import EndpointSpec, GenerateRequest, ProviderFailure
from gateway.providers import HTTPProviderAdapter


ENDPOINT = EndpointSpec(id="low-cost-a", provider="simulator", model="test-model")
REQUEST = GenerateRequest(policy="test", input="hello", max_output_tokens=8)


def sse(event: str, payload: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def adapter(client: httpx.AsyncClient) -> HTTPProviderAdapter:
    return HTTPProviderAdapter("http://provider", client=client)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 422, 429])
async def test_http_4xx_rejections_preserve_status_code_and_payload(
    status_code: int,
) -> None:
    payload_code = f"rejected_{status_code}"
    payload_retryable = status_code == 429

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={
                "error": {
                    "code": payload_code,
                    "message": "request rejected",
                    "retryable": payload_retryable,
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://provider"
    ) as client:
        with pytest.raises(ProviderFailure) as caught:
            await adapter(client).generate(ENDPOINT, REQUEST, 1000)

    failure = caught.value
    assert failure.code == payload_code
    assert failure.retryable is payload_retryable
    assert failure.status_code == status_code
    assert failure.explicit_rejection is True


@pytest.mark.asyncio
async def test_http_5xx_is_not_an_explicit_rejection() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={
                "error": {
                    "code": "provider_unavailable",
                    "message": "try later",
                    "retryable": True,
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://provider"
    ) as client:
        with pytest.raises(ProviderFailure) as caught:
            await adapter(client).generate(ENDPOINT, REQUEST, 1000)

    assert caught.value.status_code == 503
    assert caught.value.explicit_rejection is False
    assert caught.value.retryable is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": 1.5, "output_tokens": 1},
        {"input_tokens": True, "output_tokens": 1},
        {"input_tokens": 1, "output_tokens": -1},
        {"input_tokens": 1},
        [],
    ],
    ids=["fractional", "boolean", "negative", "missing-field", "container"],
)
async def test_success_usage_is_strictly_validated(usage: Any) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "ok", "usage": usage})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://provider"
    ) as client:
        with pytest.raises(ProviderFailure) as caught:
            await adapter(client).generate(ENDPOINT, REQUEST, 1000)

    assert caught.value.code == "invalid_provider_response"
    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_error_usage_is_strictly_validated_without_losing_http_context() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "error": {
                    "code": "invalid_request",
                    "message": "bad request",
                    "retryable": False,
                    "usage": {"input_tokens": False, "output_tokens": 1},
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://provider"
    ) as client:
        with pytest.raises(ProviderFailure) as caught:
            await adapter(client).generate(ENDPOINT, REQUEST, 1000)

    failure = caught.value
    assert failure.code == "invalid_provider_response"
    assert failure.retryable is False
    assert failure.status_code == 422
    assert failure.explicit_rejection is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("token", {}),
        ("token", {"text": 123}),
        ("token", []),
        ("done", {"finish_reason": 123}),
        ("done", {"usage": {"input_tokens": 0}}),
        ("done", []),
    ],
    ids=[
        "token-missing-text",
        "token-non-string-text",
        "token-container",
        "done-finish-reason",
        "done-usage",
        "done-container",
    ],
)
async def test_malformed_sse_payloads_are_classified(
    event: str, payload: Any
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse(event, payload))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://provider"
    ) as client:
        with pytest.raises(ProviderFailure) as caught:
            await anext(adapter(client).stream(ENDPOINT, REQUEST, 1000))

    assert caught.value.code == "invalid_provider_response"
    assert caught.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"error": []},
        {"error": {"code": "failed", "usage": {"input_tokens": -1, "output_tokens": 0}}},
    ],
    ids=["error-container", "error-usage"],
)
async def test_malformed_sse_error_payloads_are_classified(payload: Any) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse("error", payload))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://provider"
    ) as client:
        with pytest.raises(ProviderFailure) as caught:
            await anext(adapter(client).stream(ENDPOINT, REQUEST, 1000))

    assert caught.value.code == "invalid_provider_response"
    assert caught.value.retryable is False
