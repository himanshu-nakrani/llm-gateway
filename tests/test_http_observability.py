"""Focused ASGI tests for trace validation and error observability."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import Request

from gateway.api.main import create_app


def make_app() -> Any:
    app = create_app(service=object(), authenticator=object())

    @app.get("/_test/trace")
    async def trace(request: Request) -> dict[str, str]:
        return {
            "correlation_id": request.state.correlation_id,
            "trace_id": request.state.trace_id,
        }

    @app.get("/_test/error")
    async def error() -> None:
        raise RuntimeError("sensitive provider detail")

    return app


def client(app: Any, *, raise_app_exceptions: bool = True) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app,
            raise_app_exceptions=raise_app_exceptions,
        ),
        base_url="http://test",
    )


@pytest.mark.asyncio
async def test_trace_id_allows_64_character_boundary() -> None:
    trace_id = "t" * 64
    async with client(make_app()) as http:
        response = await http.get("/_test/trace", headers={"X-Trace-ID": trace_id})

    assert response.status_code == 200
    payload = response.json()
    assert payload["trace_id"] == trace_id
    assert response.headers["X-Trace-ID"] == trace_id
    assert response.headers["X-Correlation-ID"] == payload["correlation_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("trace_id", ["t" * 65, "", "   ", "bad\x7f"])
async def test_invalid_trace_id_returns_structured_400(trace_id: str) -> None:
    async with client(make_app()) as http:
        response = await http.get("/_test/trace", headers={"X-Trace-ID": trace_id})

    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == "invalid_request"
    assert response.headers["X-Correlation-ID"] == payload["correlation_id"]
    assert response.headers["X-Trace-ID"].startswith("trace_")


@pytest.mark.asyncio
async def test_outer_server_error_response_has_observability_headers() -> None:
    trace_id = "client-trace-id"
    async with client(make_app(), raise_app_exceptions=False) as http:
        response = await http.get("/_test/error", headers={"X-Trace-ID": trace_id})

    assert response.status_code == 500
    payload = response.json()
    assert payload["error"] == {
        "code": "internal_error",
        "message": "internal gateway error",
        "reasons": [],
    }
    assert response.headers["X-Correlation-ID"] == payload["correlation_id"]
    assert response.headers["X-Trace-ID"] == trace_id
    assert "sensitive provider detail" not in response.text
