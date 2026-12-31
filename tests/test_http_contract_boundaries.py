"""Fast ASGI contract tests for HTTP validation and authorization boundaries."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Self

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gateway.api.main import create_app
from gateway.contracts import PolicyDocument
from gateway.models import Base, RoutePolicy, Tenant
from gateway.models import Request as RequestRow
from gateway.security import AuthContext
from gateway.services.gateway import GatewayService


def auth(*scopes: str, tenant_id: str = "tenant-a") -> AuthContext:
    return AuthContext(
        tenant_id=tenant_id,
        key_id=f"key-{'-'.join(scopes)}",
        scopes=frozenset(scopes),
    )


class RecordingAuthenticator:
    def __init__(self, context: AuthContext) -> None:
        self.context = context
        self.calls: list[str | None] = []

    async def authenticate(self, authorization: str | None) -> AuthContext:
        self.calls.append(authorization)
        return self.context


class RecordingService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def generate(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("generate", kwargs))
        payload = kwargs["payload"]
        return {
            "request_id": "req_test",
            "decision": {
                "policy": payload.policy,
                "policy_revision": 1,
                "task_type": "general",
                "data_class": "public",
            },
            "cache": {"status": "bypassed", "reason": "recording_fake"},
            "correlation_id": kwargs["correlation_id"],
            "status": "completed",
        }

    async def prepare_stream(self, **kwargs: Any) -> tuple[None, None]:
        self.calls.append(("prepare_stream", kwargs))
        return None, None

    async def stream_prepared(self, row: Any, state: Any) -> AsyncIterator[str]:
        assert row is None and state is None
        yield "event: done\n\n"

    async def inspect_request(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("inspect_request", kwargs))
        return {
            "request_id": kwargs["request_id"],
            "tenant_id": kwargs["auth"].tenant_id,
            "policy": "policy",
            "policy_revision": 1,
            "task_type": "general",
            "data_class": "public",
            "status": "completed",
            "decision": {
                "policy": "policy",
                "policy_revision": 1,
                "task_type": "general",
                "data_class": "public",
            },
            "cache": {"status": "bypassed"},
            "attempts": [],
            "correlation_id": "corr_test",
            "trace_id": "trace_test",
        }

    async def list_policies(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("list_policies", kwargs))
        return {"policies": []}

    async def put_policy(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("put_policy", kwargs))
        return {
            "name": kwargs["name"],
            "revision": 1,
            "cohort_percent": 0,
            "is_current": True,
            "deployment_version": 1,
        }

    async def rollback_policy(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("rollback_policy", kwargs))
        return {
            "name": kwargs["name"],
            "revision": 1,
            "cohort_percent": 100,
            "is_current": True,
            "deployment_version": 2,
        }

    async def aggregates(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("aggregates", kwargs))
        return {"aggregates": []}


class RecordingStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def purge_expired_bodies(self, now: datetime) -> None:
        self.calls.append(("purge_expired_bodies", {"now": now}))

    def __getattr__(self, name: str) -> Any:
        async def record(*args: Any, **kwargs: Any) -> None:
            self.calls.append((name, kwargs))

        return record


class RecordingSessions:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def __call__(self) -> RecordingSessions:
        self.calls.append("connect")
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def scalars(self, query: Any) -> Any:
        self.calls.append(query)
        return SimpleNamespace(all=list)


def real_service(store: RecordingStore, sessions: RecordingSessions) -> GatewayService:
    return GatewayService(
        store=store,
        ledger=SimpleNamespace(),
        cache=SimpleNamespace(),
        provider=SimpleNamespace(),
        settings=SimpleNamespace(operator_elevation_ttl_seconds=300),
        sessions=sessions,
    )


def client(service: Any, context: AuthContext) -> httpx.AsyncClient:
    authenticator = RecordingAuthenticator(context)
    app = create_app(service=service, authenticator=authenticator)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def payload(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "policy": "policy",
        "input": "hello",
        "max_output_tokens": 32,
        "first_token_ms": 1500,
        "stream": False,
        "temperature": 0,
    }
    value.update(overrides)
    return value


def generate_headers(idempotency_key: str = "key") -> dict[str, str]:
    return {
        "Authorization": "Bearer test",
        "Idempotency-Key": idempotency_key,
    }


_UNSET = object()
LAX_JSON_COERCION = pytest.mark.xfail(
    reason="PRODUCT-011: JSON wrong types are silently coerced and dispatched",
    strict=True,
)


def coerced_json_type(field: str, value: Any) -> Any:
    return pytest.param(field, value, marks=LAX_JSON_COERCION)


async def post_generate(
    http: httpx.AsyncClient,
    body: Any = _UNSET,
    *,
    idempotency_key: str = "key",
) -> httpx.Response:
    return await http.post(
        "/v1/generate",
        json=payload() if body is _UNSET else body,
        headers=generate_headers(idempotency_key),
    )


def assert_error(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error", "correlation_id"}
    assert set(body["error"]) == {"code", "message", "reasons"}
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert isinstance(body["error"]["reasons"], list)
    assert body["correlation_id"]
    assert response.headers["X-Correlation-ID"] == body["correlation_id"]


@pytest.mark.asyncio
async def test_malformed_json_is_structured_bad_request_without_service_call() -> None:
    service = RecordingService()
    async with client(service, auth("generate")) as http:
        response = await http.post(
            "/v1/generate",
            content=b'{"policy":',
            headers={**generate_headers(), "Content-Type": "application/json"},
        )

    assert_error(response, 400, "invalid_request")
    assert service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, []], ids=["null", "list"])
async def test_non_object_json_root_is_rejected_without_service_call(body: Any) -> None:
    service = RecordingService()
    async with client(service, auth("generate")) as http:
        response = await post_generate(http, body)

    assert_error(response, 400, "invalid_request")
    assert service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        coerced_json_type("max_output_tokens", True),
        ("max_output_tokens", 1.5),
        ("max_output_tokens", None),
        coerced_json_type("max_output_tokens", "32"),
        coerced_json_type("first_token_ms", True),
        ("first_token_ms", 1.5),
        ("first_token_ms", None),
        coerced_json_type("first_token_ms", "1500"),
        coerced_json_type("stream", 1),
        ("stream", 0.5),
        ("stream", None),
        coerced_json_type("stream", "false"),
        ("policy", True),
        ("policy", 1.5),
        ("policy", None),
        ("input", False),
        ("input", 1.5),
        ("input", None),
        coerced_json_type("temperature", True),
        coerced_json_type("temperature", "1.5"),
        ("temperature", None),
        coerced_json_type("seed", True),
        ("seed", 1.5),
        coerced_json_type("seed", "7"),
    ],
)
async def test_wrong_json_types_are_not_coerced_or_dispatched(field: str, value: Any) -> None:
    service = RecordingService()
    async with client(service, auth("generate")) as http:
        response = await post_generate(http, payload(**{field: value}))

    assert_error(response, 400, "invalid_request")
    assert service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_output_tokens", 1),
        ("max_output_tokens", 32_768),
        ("first_token_ms", 1),
        ("first_token_ms", 120_000),
        ("temperature", 0),
        ("temperature", 2),
    ],
)
async def test_exact_numeric_boundaries_reach_service_unchanged(field: str, value: Any) -> None:
    service = RecordingService()
    async with client(service, auth("generate")) as http:
        response = await post_generate(http, payload(**{field: value}))

    assert response.status_code == 200, response.text
    assert len(service.calls) == 1
    method, kwargs = service.calls[0]
    assert method == "generate"
    assert getattr(kwargs["payload"], field) == value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_output_tokens", 0),
        ("max_output_tokens", 32_769),
        ("first_token_ms", 0),
        ("first_token_ms", 120_001),
        ("temperature", -0.001),
        ("temperature", 2.001),
    ],
)
async def test_adjacent_numeric_boundaries_are_rejected_without_service_call(
    field: str, value: Any
) -> None:
    service = RecordingService()
    async with client(service, auth("generate")) as http:
        response = await post_generate(http, payload(**{field: value}))

    assert_error(response, 400, "invalid_request")
    assert service.calls == []


def tools(count: int) -> list[dict[str, Any]]:
    return [{"name": f"tool-{index}", "parameters": {}} for index in range(count)]


@pytest.mark.asyncio
async def test_exactly_32_tools_are_accepted() -> None:
    service = RecordingService()
    async with client(service, auth("generate")) as http:
        response = await post_generate(http, payload(tools=tools(32)))

    assert response.status_code == 200, response.text
    assert len(service.calls) == 1
    assert len(service.calls[0][1]["payload"].tools) == 32


@pytest.mark.asyncio
async def test_33_tools_are_unprocessable_without_service_call() -> None:
    service = RecordingService()
    async with client(service, auth("generate")) as http:
        response = await post_generate(http, payload(tools=tools(33)))

    assert_error(response, 422, "unprocessable")
    assert service.calls == []


@pytest.mark.asyncio
async def test_idempotency_key_is_trimmed_before_255_character_boundary() -> None:
    service = RecordingService()
    key = "k" * 255
    async with client(service, auth("generate")) as http:
        response = await post_generate(http, idempotency_key=f" \t{key}\t ")

    assert response.status_code == 200, response.text
    assert len(service.calls) == 1
    assert service.calls[0][1]["idempotency_key"] == key


@pytest.mark.asyncio
async def test_trimmed_256_character_idempotency_key_is_rejected_without_service_call() -> None:
    service = RecordingService()
    async with client(service, auth("generate")) as http:
        response = await post_generate(http, idempotency_key=f"  {'k' * 256}\t ")

    assert_error(response, 400, "invalid_request")
    assert service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(
            "\u00a0",
            marks=pytest.mark.skip(
                reason="TEST-BOUNDARY: raw UTF-8 header bytes are not Unicode whitespace at the ASGI latin-1 boundary"
            ),
            id="nbsp-raw-utf8",
        ),
        pytest.param(
            "\u2003",
            marks=pytest.mark.skip(
                reason="TEST-BOUNDARY: raw UTF-8 header bytes are not Unicode whitespace at the ASGI latin-1 boundary"
            ),
            id="em-space-raw-utf8",
        ),
        pytest.param(
            "\u3000",
            marks=pytest.mark.skip(
                reason="TEST-BOUNDARY: raw UTF-8 header bytes are not Unicode whitespace at the ASGI latin-1 boundary"
            ),
            id="ideographic-space-raw-utf8",
        ),
    ],
)
async def test_unicode_whitespace_only_idempotency_key_is_blank(value: str) -> None:
    service = RecordingService()
    headers = [
        (b"Authorization", b"Bearer test"),
        (b"Idempotency-Key", value.encode("utf-8")),
    ]
    async with client(service, auth("generate")) as http:
        response = await http.post("/v1/generate", json=payload(), headers=headers)

    assert_error(response, 400, "invalid_request")
    assert service.calls == []


@pytest.mark.asyncio
async def test_admin_scope_cannot_generate_or_reach_service() -> None:
    service = RecordingService()
    async with client(service, auth("admin")) as http:
        response = await post_generate(http)

    assert_error(response, 403, "policy_denied")
    assert service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/v1/policies", None),
        (
            "PUT",
            "/v1/policies/policy",
            {"document": {"eligible_endpoints": ["endpoint"]}, "base_revision": 0},
        ),
        ("POST", "/v1/policies/policy/rollback", {"activate_revision": 1}),
    ],
)
async def test_generate_scope_cannot_use_admin_routes_or_cause_side_effects(
    method: str, path: str, body: dict[str, Any] | None
) -> None:
    store = RecordingStore()
    sessions = RecordingSessions()
    service = real_service(store, sessions)
    async with client(service, auth("generate")) as http:
        if body is None:
            response = await http.request(method, path)
        else:
            response = await http.request(method, path, json=body)

    assert_error(response, 403, "policy_denied")
    assert store.calls == []
    assert sessions.calls == []


@pytest.mark.asyncio
async def test_generate_scope_cannot_elevate_inspection_or_read_or_audit_records() -> None:
    store = RecordingStore()
    sessions = RecordingSessions()
    service = real_service(store, sessions)
    async with client(service, auth("generate")) as http:
        response = await http.get(
            "/v1/requests/req_test",
            headers={
                "Authorization": "Bearer test",
                "X-Operator-Elevation": "true",
                "X-Operator-Reason": "incident investigation",
            },
        )

    assert_error(response, 403, "policy_denied")
    # Routine retention may run, but denied callers cannot read or audit records.
    assert {name for name, _kwargs in store.calls} <= {"purge_expired_bodies"}
    assert sessions.calls == []


@pytest.mark.asyncio
@pytest.mark.xfail(
    reason="PRODUCT-012: whitespace-only operator elevation reasons are accepted",
    strict=True,
)
@pytest.mark.parametrize("reason", [" ", "\t", " \t "])
async def test_whitespace_only_operator_elevation_reason_is_structured_bad_request(
    reason: str,
) -> None:
    service = RecordingService()
    async with client(service, auth("admin")) as http:
        response = await http.get(
            "/v1/requests/req_test",
            headers={
                "Authorization": "Bearer test",
                "X-Operator-Elevation": "true",
                "X-Operator-Reason": reason,
            },
        )

    assert_error(response, 400, "invalid_request")
    assert service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("period", ["monthly", "all"])
async def test_supported_aggregate_periods_reach_service(period: str) -> None:
    service = RecordingService()
    async with client(service, auth("admin")) as http:
        response = await http.get("/v1/ops/aggregates", params={"period": period})

    assert response.status_code == 200, response.text
    assert len(service.calls) == 1
    assert service.calls[0][1]["period"] == period


@pytest.mark.asyncio
@pytest.mark.parametrize("period", ["", "weekly", "p" * 65])
async def test_invalid_aggregate_period_is_rejected_without_persistence_call(
    period: str,
) -> None:
    store = RecordingStore()
    sessions = RecordingSessions()
    service = real_service(store, sessions)
    async with client(service, auth("admin")) as http:
        response = await http.get("/v1/ops/aggregates", params={"period": period})

    assert_error(response, 400, "invalid_request")
    assert store.calls == []
    assert sessions.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tenant_id",
    [
        pytest.param(
            "",
            marks=pytest.mark.xfail(
                reason="PRODUCT-013: empty aggregate tenant ID is accepted", strict=True
            ),
            id="empty",
        ),
        pytest.param(
            " ",
            marks=pytest.mark.xfail(
                reason="PRODUCT-013: blank aggregate tenant ID is accepted", strict=True
            ),
            id="blank",
        ),
        pytest.param("t" * 129, id="over-128"),
    ],
)
async def test_invalid_aggregate_tenant_is_rejected_without_persistence_call(
    tenant_id: str,
) -> None:
    store = RecordingStore()
    sessions = RecordingSessions()
    service = real_service(store, sessions)
    async with client(service, auth("admin")) as http:
        response = await http.get("/v1/ops/aggregates", params={"tenant_id": tenant_id})

    assert_error(response, 400, "invalid_request")
    assert store.calls == []
    assert sessions.calls == []


@pytest.mark.asyncio
async def test_128_character_aggregate_tenant_boundary_reaches_service() -> None:
    service = RecordingService()
    tenant_id = "t" * 128
    async with client(service, auth("admin")) as http:
        response = await http.get("/v1/ops/aggregates", params={"tenant_id": tenant_id})

    assert response.status_code == 200, response.text
    assert len(service.calls) == 1
    assert service.calls[0][1]["tenant_id"] == tenant_id


@pytest.mark.asyncio
async def test_owner_cannot_select_another_aggregate_tenant_or_query_persistence() -> None:
    store = RecordingStore()
    sessions = RecordingSessions()
    service = real_service(store, sessions)
    async with client(service, auth("generate", tenant_id="tenant-a")) as http:
        response = await http.get("/v1/ops/aggregates", params={"tenant_id": "tenant-b"})

    assert_error(response, 404, "not_found")
    assert store.calls == []
    assert sessions.calls == []


@asynccontextmanager
async def owner_aggregate_client() -> AsyncIterator[httpx.AsyncClient]:
    """Exercise real owner forcing with isolated in-memory persistence, never Postgres."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as session:
            session.add_all(
                [
                    Tenant(id="tenant-a", name="Owner", status="active"),
                    Tenant(id="tenant-b", name="Other", status="active"),
                    RoutePolicy(
                        name="policy",
                        revision=1,
                        document=PolicyDocument(eligible_endpoints=["endpoint"]).model_dump(
                            mode="json"
                        ),
                        cohort_percent=100,
                        is_current=True,
                        created_by="test",
                    ),
                ]
            )
            for request_id, tenant_id in [("req-a", "tenant-a"), ("req-b", "tenant-b")]:
                session.add(
                    RequestRow(
                        id=request_id,
                        tenant_id=tenant_id,
                        policy_name="policy",
                        policy_revision=1,
                        task_type="general",
                        data_class="public",
                        status="completed",
                        cache_status="not_attempted",
                        correlation_id=f"corr-{request_id}",
                        created_at=datetime(2026, 1, 1, tzinfo=UTC),
                    )
                )
        service = GatewayService(
            store=SimpleNamespace(),
            ledger=SimpleNamespace(),
            cache=SimpleNamespace(),
            provider=SimpleNamespace(),
            settings=SimpleNamespace(operator_elevation_ttl_seconds=300),
            sessions=sessions,
        )
        app = create_app(
            service=service,
            authenticator=RecordingAuthenticator(auth("generate", tenant_id="tenant-a")),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield http
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_owner_aggregates_are_forced_to_authenticated_tenant() -> None:
    async with owner_aggregate_client() as http:
        response = await http.get("/v1/ops/aggregates", params={"period": "all"})

    assert response.status_code == 200, response.text
    assert [(item["tenant_id"], item["requests"]) for item in response.json()["aggregates"]] == [
        ("tenant-a", 1)
    ]
