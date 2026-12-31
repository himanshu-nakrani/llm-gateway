from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from gateway.contracts import (
    CacheEntry,
    CachePolicy,
    DataClass,
    EndpointSpec,
    GenerateRequest,
    PolicyDocument,
    ResolvedPolicy,
    Usage,
)
from gateway.domain import request_fingerprint
from gateway.services.cache import (
    RedisCacheStore,
    _decode_entry,
    _encode_entry,
)


def endpoint_fingerprint(endpoints: tuple[EndpointSpec, ...]) -> str:
    policy = ResolvedPolicy(
        name="policy",
        revision=1,
        document=PolicyDocument(
            eligible_endpoints=sorted(endpoint.id for endpoint in endpoints),
            cache=CachePolicy(enabled=True, data_version="data-v1"),
        ),
    )
    return request_fingerprint(
        tenant_id="tenant-a",
        access_scope="generate",
        request=GenerateRequest(policy="policy", input="hello"),
        policy=policy,
        data_class=DataClass.PUBLIC,
        eligible_endpoint_ids=[endpoint.id for endpoint in endpoints],
        eligible_endpoints=endpoints,
    )


def test_fingerprint_binds_endpoint_identity_and_configuration() -> None:
    first = EndpointSpec(
        id="a",
        provider="provider-a",
        model="model-a",
        regions=("us", "eu"),
        max_context=8192,
    )
    second = EndpointSpec(id="b", provider="provider-b", model="model-b")
    baseline = endpoint_fingerprint((first, second))

    assert baseline == endpoint_fingerprint((second, first))
    assert baseline != endpoint_fingerprint(
        (replace(first, provider="provider-new"), second)
    )
    assert baseline != endpoint_fingerprint((replace(first, model="model-new"), second))
    assert baseline != endpoint_fingerprint((replace(first, max_context=16_384), second))
    assert baseline != endpoint_fingerprint((replace(first, supports_tools=True), second))


def valid_entry() -> CacheEntry:
    return CacheEntry(
        tenant_id="tenant-a",
        endpoint_id="endpoint-a",
        request_hash="a" * 64,
        output="response",
        usage=Usage(input_tokens=11, output_tokens=7),
        data_version="data-v1",
        finish_reason="stop",
    )


def valid_payload() -> dict[str, Any]:
    return json.loads(_encode_entry(valid_entry()))


class RawRedis:
    def __init__(self, value: Any = None) -> None:
        self.value = value

    async def get(self, _key: str) -> Any:
        return self.value

    async def set(self, _key: str, value: bytes, *, ex: int) -> None:
        self.value = value


@pytest.mark.asyncio
async def test_valid_cache_entry_round_trip() -> None:
    redis = RawRedis()
    store = RedisCacheStore(redis)
    entry = valid_entry()

    await store.set("key", entry, 60)

    assert await store.get("key") == entry


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
@pytest.mark.parametrize("value", [True, False, 1.5, 1.0, -1, "1", None])
async def test_malformed_token_counts_are_cache_misses(field: str, value: Any) -> None:
    payload = valid_payload()
    payload["entry"]["usage"][field] = value
    store = RedisCacheStore(RawRedis(json.dumps(payload).encode()))

    assert await store.get("key") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenant_id", None),
        ("tenant_id", 7),
        ("tenant_id", ""),
        ("request_hash", None),
        ("request_hash", 7),
        ("request_hash", ""),
        ("output", None),
        ("output", 7),
        ("output", ["response"]),
        ("endpoint_id", None),
        ("data_version", None),
        ("finish_reason", None),
        ("finish_reason", 7),
        ("finish_reason", False),
    ],
)
async def test_malformed_cache_fields_are_misses(field: str, value: Any) -> None:
    payload = valid_payload()
    payload["entry"][field] = value
    store = RedisCacheStore(RawRedis(json.dumps(payload).encode()))

    assert await store.get("key") is None


@pytest.mark.parametrize("version", [True, 1.0, "1", None, 2])
def test_incompatible_cache_versions_are_misses(version: Any) -> None:
    payload = valid_payload()
    payload["version"] = version

    assert _decode_entry(json.dumps(payload)) is None


@pytest.mark.parametrize(
    "raw",
    [
        None,
        7,
        [],
        {},
        bytearray(b"{}"),
        b"\xff",
        "[]",
        "null",
        '"text"',
        '{"version":1,"entry":[]}',
        '{"version":1,"entry":{"usage":[]}}',
    ],
)
def test_incompatible_cache_containers_are_misses(raw: Any) -> None:
    assert _decode_entry(raw) is None
