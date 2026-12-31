"""Focused regressions for the operations-console API contract."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.responses import StreamingResponse

from gateway.api.errors import APIError
from gateway.api.routes import generate
from gateway.api.schemas import PolicyWriteRequest
from gateway.contracts import DataClass, GenerateRequest, PolicyDocument, ResolvedPolicy
from gateway.models import Request
from gateway.security import AuthContext
from gateway.services.gateway import GatewayService


def auth(*scopes: str, tenant_id: str = "tenant-a") -> AuthContext:
    return AuthContext(
        tenant_id=tenant_id,
        key_id=f"key-{scopes[0]}",
        scopes=frozenset(scopes),
        data_class=DataClass.PUBLIC,
    )


def service_for(store: Any) -> GatewayService:
    return GatewayService(
        store=store,
        ledger=SimpleNamespace(),
        cache=SimpleNamespace(),
        provider=SimpleNamespace(),
        settings=SimpleNamespace(operator_elevation_ttl_seconds=300),
        sessions=object(),
    )


def route_request(service: Any, authenticator: Any) -> Any:
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                gateway_service=service,
                authenticator=authenticator,
            )
        ),
        state=SimpleNamespace(correlation_id="corr-test", trace_id="trace-test"),
        headers={},
    )


class StaticAuthenticator:
    def __init__(self, context: AuthContext) -> None:
        self.context = context

    async def authenticate(self, authorization: str | None) -> AuthContext:
        return self.context


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "", " \t "])
async def test_blank_nonstreaming_idempotency_key_is_structured_bad_request(
    key: str | None,
) -> None:
    request = route_request(SimpleNamespace(), StaticAuthenticator(auth("generate")))
    payload = GenerateRequest(policy="policy", input="hello", stream=False)

    with pytest.raises(APIError) as caught:
        await generate(payload, request, idempotency_key=key)

    assert caught.value.status_code == 400
    assert caught.value.code == "invalid_request"


class PreparingStreamService:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.preparation: dict[str, Any] = {}

    async def prepare_stream(self, **kwargs: Any) -> tuple[None, str]:
        self.calls.append("prepare")
        self.preparation = kwargs
        return None, "prepared-state"

    async def stream_prepared(self, row: Any, state: Any) -> Any:
        self.calls.append("stream")
        assert row is None
        assert state == "prepared-state"
        yield "event: done\n\n"


@pytest.mark.asyncio
async def test_blank_streaming_key_is_absent_and_stream_remains_two_phase() -> None:
    service = PreparingStreamService()
    request = route_request(service, StaticAuthenticator(auth("generate")))
    payload = GenerateRequest(policy="policy", input="hello", stream=True)

    response = await generate(payload, request, idempotency_key=" \t ")

    assert isinstance(response, StreamingResponse)
    assert service.calls == ["prepare"]
    assert service.preparation["idempotency_key"] is None
    chunks = [chunk async for chunk in response.body_iterator]
    assert chunks == ["event: done\n\n"]
    assert service.calls == ["prepare", "stream"]


class AdmissionStore:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def purge_expired_bodies(self, now: datetime) -> None:
        raise AssertionError("blank keys must not purge idempotency records")

    async def get_request_by_idempotency(self, tenant_id: str, key: str) -> Any:
        raise AssertionError("blank keys must not look up idempotency records")

    async def resolve_policy(self, name: str, request_id: str) -> ResolvedPolicy:
        return ResolvedPolicy(
            name=name,
            revision=1,
            document=PolicyDocument(eligible_endpoints=["endpoint"]),
        )

    async def get_or_create_request(self, **kwargs: Any) -> tuple[Any, bool]:
        self.created.append(kwargs)
        return SimpleNamespace(), True


@pytest.mark.asyncio
async def test_service_treats_blank_idempotency_keys_as_independent_absent_keys() -> None:
    store = AdmissionStore()
    service = service_for(store)
    payload = GenerateRequest(policy="policy", input="hello")

    first_row, first_state = await service._create_state(
        auth=auth("generate"),
        payload=payload,
        idempotency_key=" ",
        correlation_id="corr-first",
        trace_id="trace-first",
    )
    second_row, second_state = await service._create_state(
        auth=auth("generate"),
        payload=payload,
        idempotency_key="\t",
        correlation_id="corr-second",
        trace_id="trace-second",
    )

    assert first_row is second_row is None
    assert first_state is not None and second_state is not None
    assert first_state.request_id != second_state.request_id
    assert [item["idempotency_key"] for item in store.created] == [None, None]


class PolicyStore:
    def __init__(self) -> None:
        self.publish_kwargs: dict[str, Any] = {}

    async def publish_policy(self, **kwargs: Any) -> Any:
        self.publish_kwargs = kwargs
        return SimpleNamespace(
            name=kwargs["name"],
            revision=kwargs["base_revision"] + 1,
            cohort_percent=kwargs["cohort_percent"] or 0,
            is_current=False,
            deployment_version=kwargs["base_deployment_version"] or 1,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cohort_percent", "activate_revision", "expected_token"),
    [(None, None, None), (25, None, 7), (None, 2, 7)],
)
async def test_deployment_token_is_checked_only_for_deployment_mutations(
    cohort_percent: int | None,
    activate_revision: int | None,
    expected_token: int | None,
) -> None:
    store = PolicyStore()
    service = service_for(store)
    payload = PolicyWriteRequest(
        document=PolicyDocument(eligible_endpoints=["endpoint"]),
        base_revision=2,
        base_deployment_version=7,
        cohort_percent=cohort_percent,
        activate_revision=activate_revision,
    )

    await service.put_policy(auth=auth("admin"), name="policy", payload=payload)

    assert store.publish_kwargs["base_deployment_version"] == expected_token


class InspectionStore:
    def __init__(self, row: Request) -> None:
        self.row = row
        self.audits: list[dict[str, Any]] = []

    async def purge_expired_bodies(self, now: datetime) -> None:
        return None

    async def get_request(self, request_id: str, *, tenant_id: str) -> Request | None:
        return self.row if request_id == self.row.id and tenant_id == self.row.tenant_id else None

    async def get_request_for_operator(self, request_id: str) -> Request | None:
        return self.row if request_id == self.row.id else None

    async def record_audit_event(self, **kwargs: Any) -> None:
        self.audits.append(kwargs)


def stored_request() -> Request:
    return Request(
        id="req-inspect",
        tenant_id="tenant-a",
        policy_name="policy",
        policy_revision=1,
        task_type="general",
        data_class="public",
        status="succeeded",
        cache_status="not_attempted",
        cache_reason=None,
        decision_document={
            "policy": "policy",
            "policy_revision": 1,
            "task_type": "general",
            "data_class": "public",
            "eligible": [],
            "excluded": [],
            "selected_reason": None,
            "route": None,
        },
        correlation_id="corr-inspect",
        trace_id="trace-inspect",
        response_body="owner output",
        response_body_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )


@pytest.mark.asyncio
async def test_owner_and_elevated_inspection_include_tenant_but_elevated_omits_output() -> None:
    store = InspectionStore(stored_request())
    service = service_for(store)

    owner = await service.inspect_request(
        auth=auth("generate"), request_id="req-inspect"
    )
    elevated = await service.inspect_request(
        auth=auth("admin", tenant_id="tenant-operator"),
        request_id="req-inspect",
        operator_reason="support investigation",
    )

    assert owner.tenant_id == elevated.tenant_id == "tenant-a"
    assert owner.output == "owner output"
    assert elevated.output is None
    assert len(store.audits) == 1


class PolicyListStore:
    async def list_policies(self) -> list[Any]:
        return [
            SimpleNamespace(
                name="policy",
                revision=3,
                document=PolicyDocument(eligible_endpoints=["endpoint"]).model_dump(
                    mode="json"
                ),
                cohort_percent=0,
                is_current=False,
                deployment_version=4,
                created_by="key-creator",
                created_at=datetime.now(timezone.utc),
            )
        ]


@pytest.mark.asyncio
async def test_policy_view_includes_creator_for_console_history() -> None:
    response = await service_for(PolicyListStore()).list_policies(auth=auth("admin"))

    assert response.policies[0].created_by == "key-creator"
