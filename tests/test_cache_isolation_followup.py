from __future__ import annotations

import random
from dataclasses import replace

import pytest
from test_domain import make_fact, make_policy, make_request
from test_infrastructure import FakeClock, FakeRedis, make_entry, opaque

from gateway.contracts import (
    CachePolicy,
    DataClass,
    EndpointSpec,
    GenerateRequest,
    ResolvedPolicy,
)
from gateway.domain import request_fingerprint
from gateway.services.cache import RedisCacheStore


def fingerprint_for(
    endpoints: tuple[EndpointSpec, ...],
    *,
    endpoint_ids: tuple[str, ...] | None = None,
    request: GenerateRequest | None = None,
    policy: ResolvedPolicy | None = None,
) -> str:
    if policy is None:
        policy = make_policy(
            eligible_endpoints=sorted(endpoint.id for endpoint in endpoints),
            cache=CachePolicy(enabled=True, data_version="v1"),
        )
    return request_fingerprint(
        tenant_id="tenant-a",
        access_scope="generate",
        request=request if request is not None else make_request(),
        policy=policy,
        data_class=DataClass.PUBLIC,
        eligible_endpoint_ids=(
            tuple(endpoint.id for endpoint in endpoints) if endpoint_ids is None else endpoint_ids
        ),
        eligible_endpoints=endpoints,
    )


def test_fingerprint_canonicalizes_seeded_endpoint_and_collection_order() -> None:
    # Arrange Unicode endpoint identities and collections with meaningful orderings.
    first = make_fact(
        "a-😀",
        regions=("us", "eu", "apac"),
        data_classes=(
            DataClass.PUBLIC,
            DataClass.CUSTOMER,
            DataClass.REGULATED,
        ),
    ).endpoint
    second = make_fact(
        "b-é",
        regions=("eu", "us"),
        data_classes=(DataClass.REGULATED, DataClass.PUBLIC),
    ).endpoint
    policy = make_policy(
        eligible_endpoints=[first.id, second.id],
        cache=CachePolicy(enabled=True, data_version="v1"),
    )
    baseline = fingerprint_for(
        (first, second),
        endpoint_ids=(second.id, first.id, first.id),
        policy=policy,
    )
    rng = random.Random(0xCACE)

    for _ in range(12):
        # Act: shuffle endpoint, ID, region, and data-class input ordering.
        endpoints = [first, second]
        rng.shuffle(endpoints)
        reordered = []
        for endpoint in endpoints:
            regions = list(endpoint.regions)
            data_classes = list(endpoint.data_classes)
            rng.shuffle(regions)
            rng.shuffle(data_classes)
            reordered.append(
                replace(
                    endpoint,
                    regions=tuple(regions),
                    data_classes=tuple(data_classes),
                )
            )
        endpoint_ids = [endpoint.id for endpoint in reordered]
        rng.shuffle(endpoint_ids)
        endpoint_ids.append(endpoint_ids[0])

        # Assert only semantic identity, not collection order or duplicates, matters.
        assert (
            fingerprint_for(
                tuple(reordered),
                endpoint_ids=tuple(endpoint_ids),
                policy=policy,
            )
            == baseline
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("regions", ("eu",), id="regions"),
        pytest.param("data_classes", (DataClass.PUBLIC,), id="data-classes"),
        pytest.param("supports_schema", False, id="schema-support"),
        pytest.param("enabled", False, id="enabled-state"),
    ],
)
def test_fingerprint_binds_endpoint_routing_identity_fields(field: str, value: object) -> None:
    # Arrange a baseline and change one cache-relevant endpoint field.
    original = make_fact("a").endpoint
    other = make_fact("b").endpoint
    baseline = fingerprint_for((original, other))
    changed = replace(original, **{field: value})

    # Act
    changed_fingerprint = fingerprint_for((changed, other))

    # Assert
    assert changed_fingerprint != baseline


def test_fingerprint_handles_large_astral_input_at_utf8_byte_boundary() -> None:
    # Arrange exactly 100000 UTF-8 bytes using four-byte characters.
    endpoint = make_fact("a").endpoint
    large_input = "😀" * 25_000
    baseline = fingerprint_for((endpoint,), request=make_request(input=large_input))

    # Act: change only the final astral code point at the same boundary.
    changed = fingerprint_for((endpoint,), request=make_request(input=large_input[:-1] + "😁"))

    # Assert the UTF-8 boundary is exercised and distinct input cannot collide here.
    assert len(large_input.encode("utf-8")) == 100_000
    assert len(baseline) == 64
    assert changed != baseline


def _scoped_key(tenant_id: str, key: str = "shared") -> str:
    return f"t:{opaque(tenant_id)}:{key}"


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tenant_view", [False, True], ids=["physical-key", "tenant-view"])
async def test_valid_serialized_entry_for_another_tenant_misses_same_physical_key(
    use_tenant_view: bool,
) -> None:
    # Arrange a valid tenant-b serialization at tenant-a's exact scoped key.
    redis = FakeRedis(FakeClock())
    store = RedisCacheStore(redis, prefix="test:cache")
    other_tenant_entry = make_entry("tenant-b", opaque("request-b"), output="other tenant response")
    await store.for_tenant("tenant-b").set("shared", other_tenant_entry, 60)
    source_key = f"test:cache:{_scoped_key('tenant-b')}"
    target_key = f"test:cache:{_scoped_key('tenant-a')}"
    redis.values[target_key] = redis.values[source_key]
    redis.expiries[target_key] = redis.expiries[source_key]
    assert await store.for_tenant("tenant-b").get("shared") == other_tenant_entry

    # Act through both the physical-key and explicitly tenant-bound read paths.
    if use_tenant_view:
        result = await store.for_tenant("tenant-a").get("shared")
    else:
        result = await store.get(_scoped_key("tenant-a"))

    # Assert a valid payload is still a miss when its embedded tenant is wrong.
    assert result is None


@pytest.mark.asyncio
async def test_mismatched_tenant_view_write_preserves_existing_redis_state() -> None:
    # Arrange an existing value and TTL at the scoped physical key.
    redis = FakeRedis(FakeClock())
    store = RedisCacheStore(redis, prefix="test:cache")
    existing = make_entry("tenant-a", opaque("request-a"), output="original")
    await store.for_tenant("tenant-a").set("shared", existing, 60)
    values_before = dict(redis.values)
    expiries_before = dict(redis.expiries)

    # Act: attempt to overwrite it with another tenant's entry and a new TTL.
    with pytest.raises(ValueError, match="tenant"):
        await store.for_tenant("tenant-a").set(
            "shared", make_entry("tenant-b", opaque("request-b")), 120
        )

    # Assert neither the serialized value nor any Redis expiry changed.
    assert redis.values == values_before
    assert redis.expiries == expiries_before
    assert await store.for_tenant("tenant-a").get("shared") == existing


@pytest.mark.asyncio
async def test_mismatched_physical_scope_write_preserves_existing_redis_state() -> None:
    # Arrange an existing value at a tenant-a physical scope.
    redis = FakeRedis(FakeClock())
    store = RedisCacheStore(redis, prefix="test:cache")
    existing = make_entry("tenant-a", opaque("request-a"), output="original")
    await store.for_tenant("tenant-a").set("shared", existing, 60)
    values_before = dict(redis.values)
    expiries_before = dict(redis.expiries)

    # Act: address that scope directly while supplying a tenant-b entry.
    with pytest.raises(ValueError, match="tenant"):
        await store.set(
            _scoped_key("tenant-a"),
            make_entry("tenant-b", opaque("request-b")),
            120,
        )

    # Assert the rejected write is a complete no-op on Redis state.
    assert redis.values == values_before
    assert redis.expiries == expiries_before
    assert await store.for_tenant("tenant-a").get("shared") == existing
