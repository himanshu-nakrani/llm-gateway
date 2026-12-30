"""Stateless FastAPI surface for local provider failure and load testing.

Run with ``uvicorn simulator.main:app --port 8001``.  Every request carries its
own endpoint, timeout, and scenario; the application has no mutable scenario
registry and needs no provider credentials.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from math import ceil
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from gateway.contracts import (
    EndpointSpec,
    GenerateRequest,
    ProviderFailure,
    ProviderResult,
)
from gateway.providers.simulator import SimulatorAdapter, SimulatorScenario


class SimulatorGenerateBody(BaseModel):
    """Self-contained simulator dispatch; no server-side scenario state."""

    model_config = ConfigDict(extra="forbid")

    endpoint: EndpointSpec
    request: GenerateRequest
    scenario: SimulatorScenario = Field(default_factory=SimulatorScenario)
    timeout_ms: int = Field(ge=0)


def _error_payload(error: ProviderFailure) -> dict[str, Any]:
    return {
        "error": {
            "code": error.code,
            "message": error.message,
            "retryable": error.retryable,
            "retry_after_ms": error.retry_after_ms,
            "usage": (
                None
                if error.usage is None
                else {
                    "input_tokens": error.usage.input_tokens,
                    "output_tokens": error.usage.output_tokens,
                }
            ),
        }
    }


def _error_response(
    error: ProviderFailure, scenario: SimulatorScenario
) -> JSONResponse:
    if error.code == "rate_limited":
        status_code = 429
    elif error.code == "timeout":
        status_code = 504
    elif error.code == "provider_unavailable" and scenario.failure == "server_error":
        status_code = scenario.status_code
    else:
        status_code = 502
    headers = None
    if error.retry_after_ms is not None:
        headers = {"Retry-After": str(ceil(error.retry_after_ms / 1000))}
    return JSONResponse(
        status_code=status_code,
        content=_error_payload(error),
        headers=headers,
    )


def _result_payload(result: ProviderResult) -> dict[str, Any]:
    return {
        "text": result.text,
        "usage": (
            None
            if result.usage is None
            else {
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
            }
        ),
        "finish_reason": result.finish_reason,
        "provider_request_id": result.provider_request_id,
    }


def _sse(event: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n"


def create_app() -> FastAPI:
    """Create an isolated, stateless simulator application."""

    app = FastAPI(title="Deterministic LLM provider simulator")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "invalid_request",
                    "message": "invalid simulator request",
                    "retryable": False,
                    "retry_after_ms": None,
                    "usage": None,
                }
            },
        )

    @app.post("/v1/endpoints/{endpoint_id}/generate")
    async def generate(endpoint_id: str, body: SimulatorGenerateBody) -> Any:
        if endpoint_id != body.endpoint.id:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_request",
                        "message": "endpoint path and body do not match",
                        "retryable": False,
                        "retry_after_ms": None,
                        "usage": None,
                    }
                },
            )

        adapter = SimulatorAdapter({body.endpoint.id: body.scenario})
        if body.request.stream:
            return StreamingResponse(
                _stream(body, adapter),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache"},
            )

        try:
            result = await adapter.generate(
                body.endpoint, body.request, body.timeout_ms
            )
        except ProviderFailure as error:
            return _error_response(error, body.scenario)
        return _result_payload(result)

    async def _stream(
        body: SimulatorGenerateBody, adapter: SimulatorAdapter
    ) -> AsyncIterator[str]:
        emitted = False
        try:
            async for chunk in adapter.stream(
                body.endpoint, body.request, body.timeout_ms
            ):
                if chunk.text:
                    emitted = True
                    yield _sse("token", {"text": chunk.text})
                if chunk.finish_reason is not None:
                    yield _sse(
                        "done",
                        {
                            "usage": (
                                None
                                if chunk.usage is None
                                else {
                                    "input_tokens": chunk.usage.input_tokens,
                                    "output_tokens": chunk.usage.output_tokens,
                                }
                            ),
                            "finish_reason": chunk.finish_reason,
                        },
                    )
        except ProviderFailure as error:
            event = "interrupted" if emitted else "error"
            yield _sse(event, _error_payload(error))

    return app


app = create_app()


__all__ = ["SimulatorGenerateBody", "app", "create_app"]
