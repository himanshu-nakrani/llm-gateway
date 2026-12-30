"""HTTP routes; application services own all correctness decisions."""

from __future__ import annotations

import time
from typing import Any, AsyncIterator
from uuid import uuid4

import anyio
from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import StreamingResponse

from gateway.api.errors import APIError
from gateway.api.schemas import (
    AggregateListResponse,
    GenerateResponse,
    PolicyListResponse,
    PolicyWriteRequest,
    PolicyWriteResponse,
    RequestView,
    RollbackRequest,
)
from gateway.contracts import GenerateRequest
from gateway.security import AuthContext


router = APIRouter()


def _service(request: Request) -> Any:
    return request.app.state.gateway_service


async def _auth(request: Request) -> AuthContext:
    return await request.app.state.authenticator.authenticate(
        request.headers.get("Authorization")
    )


def _correlation_id(request: Request) -> str:
    return getattr(request.state, "correlation_id", f"corr_{uuid4().hex}")


def _trace_id(request: Request) -> str:
    return getattr(request.state, "trace_id", f"trace_{uuid4().hex}")


async def _with_first_event(first_event: str, events: Any) -> AsyncIterator[str]:
    try:
        yield first_event
        async for event in events:
            yield event
    finally:
        with anyio.CancelScope(shield=True):
            await events.aclose()


@router.post("/v1/generate", response_model=GenerateResponse)
async def generate(
    payload: GenerateRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    admission_started = time.monotonic()
    auth = await _auth(request)
    auth.require("generate")
    if not payload.stream and (not idempotency_key or not idempotency_key.strip()):
        raise APIError(400, "invalid_request", "Idempotency-Key is required for non-streaming requests")
    if idempotency_key is not None and len(idempotency_key) > 255:
        raise APIError(400, "invalid_request", "Idempotency-Key is too long")

    kwargs = {
        "auth": auth,
        "payload": payload,
        "idempotency_key": idempotency_key.strip() if idempotency_key else None,
        "correlation_id": _correlation_id(request),
        "trace_id": _trace_id(request),
        "admission_started": admission_started,
    }
    if payload.stream:
        events: Any = _service(request).stream_generate(**kwargs)
        try:
            # Admission errors must be known before StreamingResponse sends a
            # 200 header. The first event is normally the stored decision.
            first_event = await anext(events)
        except StopAsyncIteration:
            first_event = None
        except BaseException:
            with anyio.CancelScope(shield=True):
                await events.aclose()
            raise
        if first_event is None:
            return StreamingResponse(
                events,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        return StreamingResponse(
            _with_first_event(first_event, events),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return await _service(request).generate(**kwargs)


@router.get("/v1/requests/{request_id}", response_model=RequestView)
async def inspect_request(request_id: str, request: Request) -> Any:
    auth = await _auth(request)
    elevated = request.headers.get("X-Operator-Elevation", "").lower() == "true"
    reason = request.headers.get("X-Operator-Reason")
    if elevated and not reason:
        raise APIError(400, "invalid_request", "operator elevation requires a reason")
    return await _service(request).inspect_request(
        auth=auth,
        request_id=request_id,
        operator_reason=reason if elevated else None,
    )


@router.get("/v1/policies", response_model=PolicyListResponse)
async def list_policies(request: Request) -> Any:
    auth = await _auth(request)
    return await _service(request).list_policies(auth=auth)


@router.put("/v1/policies/{name}", response_model=PolicyWriteResponse)
async def put_policy(name: str, payload: PolicyWriteRequest, request: Request) -> Any:
    auth = await _auth(request)
    return await _service(request).put_policy(auth=auth, name=name, payload=payload)


@router.post("/v1/policies/{name}/rollback", response_model=PolicyWriteResponse)
async def rollback_policy(name: str, payload: RollbackRequest, request: Request) -> Any:
    auth = await _auth(request)
    return await _service(request).rollback_policy(auth=auth, name=name, payload=payload)


@router.get("/v1/ops/aggregates", response_model=AggregateListResponse)
async def aggregates(
    request: Request,
    period: str = Query(default="monthly", min_length=1, max_length=64),
    tenant_id: str | None = Query(default=None, max_length=128),
) -> Any:
    auth = await _auth(request)
    return await _service(request).aggregates(
        auth=auth, period=period, tenant_id=tenant_id
    )
