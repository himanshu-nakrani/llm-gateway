from __future__ import annotations

from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

from gateway.contracts import EndpointSpec, GenerateRequest, ProviderFailure, Usage
from gateway.providers.http import HTTPProviderAdapter, _retry_after_header

ENDPOINT = EndpointSpec(id="endpoint-a", provider="provider-a", model="model-a")
REQUEST = GenerateRequest(policy="policy", input="hello")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"text": None},
        {"text": 42},
        {"text": ["ok"]},
        {"text": "ok", "finish_reason": None},
        {"text": "ok", "finish_reason": 42},
        {"text": "ok", "finish_reason": False},
    ],
    ids=(
        "null-text",
        "numeric-text",
        "container-text",
        "null-finish-reason",
        "numeric-finish-reason",
        "boolean-finish-reason",
    ),
)
async def test_http_success_rejects_malformed_text_and_finish_reason(
    payload: Any,
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://provider"
    ) as client:
        with pytest.raises(ProviderFailure) as caught:
            await HTTPProviderAdapter("http://provider", client=client).generate(
                ENDPOINT, REQUEST, 1000
            )

    assert caught.value.code == "invalid_provider_response"
    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_http_success_preserves_valid_text_finish_reason_and_usage() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "text": "",
                "finish_reason": "length",
                "usage": {"input_tokens": 0, "output_tokens": 3},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://provider"
    ) as client:
        result = await HTTPProviderAdapter("http://provider", client=client).generate(
            ENDPOINT, REQUEST, 1000
        )

    assert result.text == ""
    assert result.finish_reason == "length"
    assert result.usage == Usage(input_tokens=0, output_tokens=3)


@pytest.mark.parametrize("value", ["inf", "+inf", "-inf", "nan", "1e309"])
def test_non_finite_retry_after_is_ignored(value: str) -> None:
    response = httpx.Response(429, headers={"Retry-After": value})

    assert _retry_after_header(response) is None


@pytest.mark.parametrize(("value", "expected"), [("2", 2000), ("0.25", 250), ("0", 0)])
def test_valid_retry_after_seconds_are_preserved(value: str, expected: int) -> None:
    response = httpx.Response(429, headers={"Retry-After": value})

    assert _retry_after_header(response) == expected


def test_retry_after_http_date_is_relative_to_current_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    retry_at = datetime.fromtimestamp(now + 30, tz=timezone.utc)
    monkeypatch.setattr("gateway.providers.http.time.time", lambda: now)
    response = httpx.Response(
        429,
        headers={"Retry-After": format_datetime(retry_at, usegmt=True)},
    )

    assert _retry_after_header(response) == 30_000
