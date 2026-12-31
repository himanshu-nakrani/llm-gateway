"""FastAPI application factory and cross-cutting HTTP behavior."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from gateway.api.errors import APIError
from gateway.api.routes import router
from gateway.contracts import BudgetExceeded, BudgetStoreUnavailable, ProviderFailure
from gateway.security import AuthenticationError, AuthorizationError, Authenticator


logger = logging.getLogger("gateway.api")


def _error_payload(request: Request, code: str, message: str, reasons: list[Any] | None = None) -> dict[str, Any]:
    return {
        "error": {"code": code, "message": message, "reasons": reasons or []},
        "correlation_id": getattr(request.state, "correlation_id", f"corr_{uuid4().hex}"),
    }


def _observability_headers(request: Request) -> dict[str, str]:
    return {
        "X-Correlation-ID": request.state.correlation_id,
        "X-Trace-ID": request.state.trace_id,
    }


def _valid_trace_id(trace_id: str) -> bool:
    return (
        0 < len(trace_id) <= 64
        and bool(trace_id.strip())
        and all(character.isprintable() for character in trace_id)
    )


def create_app(service: Any | None = None, authenticator: Authenticator | None = None) -> FastAPI:
    if service is None or authenticator is None:
        if service is not None or authenticator is not None:
            raise ValueError("service and authenticator must be supplied together")
        from gateway.api.deps import build_runtime

        service, authenticator = build_runtime()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        runtime = getattr(service, "runtime", None)
        if runtime is not None:
            await runtime.startup()
        try:
            yield
        finally:
            if runtime is not None:
                await runtime.shutdown()

    app = FastAPI(title="Intelligent LLM Gateway", version="0.1.0", lifespan=lifespan)
    app.state.gateway_service = service
    app.state.authenticator = authenticator

    @app.middleware("http")
    async def correlation_middleware(request: Request, call_next: Any) -> Any:
        # Correlation IDs identify one admission and are unique in Postgres;
        # never let a reused client header collapse two distinct requests.
        request.state.correlation_id = f"corr_{uuid4().hex}"
        trace_id = request.headers.get("X-Trace-ID")
        if trace_id is not None and not _valid_trace_id(trace_id):
            request.state.trace_id = f"trace_{uuid4().hex}"
            return JSONResponse(
                status_code=400,
                content=_error_payload(
                    request,
                    "invalid_request",
                    "X-Trace-ID must be a non-blank printable value of at most 64 characters",
                ),
                headers=_observability_headers(request),
            )
        request.state.trace_id = trace_id or f"trace_{uuid4().hex}"
        response = await call_next(request)
        response.headers.update(_observability_headers(request))
        return response

    @app.exception_handler(APIError)
    async def api_error_handler(request: Request, exc: APIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(request, exc.code, exc.message, exc.reasons),
            headers={"X-Correlation-ID": getattr(request.state, "correlation_id", "")},
        )

    @app.exception_handler(AuthenticationError)
    async def authentication_handler(request: Request, exc: AuthenticationError) -> JSONResponse:
        return JSONResponse(
            status_code=401,
            content=_error_payload(request, "unauthenticated", str(exc)),
        )

    @app.exception_handler(AuthorizationError)
    async def authorization_handler(request: Request, exc: AuthorizationError) -> JSONResponse:
        return JSONResponse(
            status_code=403,
            content=_error_payload(request, "policy_denied", str(exc)),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        reasons = [
            {"location": list(error["loc"]), "reason": error["type"]}
            for error in exc.errors()
        ]
        unprocessable = any(
            "response_schema" in error["loc"] or "tools" in error["loc"]
            for error in exc.errors()
        )
        return JSONResponse(
            status_code=422 if unprocessable else 400,
            content=_error_payload(
                request,
                "unprocessable" if unprocessable else "invalid_request",
                "schema or tool validation failed" if unprocessable else "request validation failed",
                reasons,
            ),
        )

    @app.exception_handler(BudgetExceeded)
    async def budget_handler(request: Request, exc: BudgetExceeded) -> JSONResponse:
        return JSONResponse(
            status_code=429,
            content=_error_payload(request, "budget_exceeded", "tenant budget exceeded"),
        )

    @app.exception_handler(BudgetStoreUnavailable)
    async def budget_store_handler(request: Request, exc: BudgetStoreUnavailable) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content=_error_payload(request, "budget_store_unavailable", "budget store is unavailable"),
        )

    @app.exception_handler(ProviderFailure)
    async def provider_handler(request: Request, exc: ProviderFailure) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content=_error_payload(request, "provider_unavailable", "provider request failed"),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "not_found" if exc.status_code == 404 else "invalid_request"
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(request, code, str(exc.detail)),
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled gateway error", exc_info=exc)
        if not hasattr(request.state, "correlation_id"):
            request.state.correlation_id = f"corr_{uuid4().hex}"
        if not hasattr(request.state, "trace_id"):
            request.state.trace_id = f"trace_{uuid4().hex}"
        return JSONResponse(
            status_code=500,
            content=_error_payload(request, "internal_error", "internal gateway error"),
            headers=_observability_headers(request),
        )

    @app.get("/healthz", tags=["system"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(router)
    return app


app = create_app()
