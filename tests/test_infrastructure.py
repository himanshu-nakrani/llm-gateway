"""Focused infrastructure tests; no Redis server or external service required."""

from __future__ import annotations

import asyncio
import hashlib
import json

import pytest

from gateway.contracts import CacheEntry, EndpointFacts, EndpointSpec, Usage
from gateway.services.cache import InMemoryCacheStore, RedisCacheStore
from gateway.services.health import (
    InMemoryHealthStore,
    RedisHealthStore,
    merge_endpoint_facts,
)
from gateway.services.quota import (
    QuotaExceeded,
    QuotaStoreUnavailable,
    RedisQuotaStore,
)


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeRedis:
    """Small async Redis fake for cache values and the quota Lua operation."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.values: dict[str, bytes] = {}
        self.expiries: dict[str, int] = {}
        self.counters: dict[str, int] = {}
        self.counter_expiries: dict[str, int] = {}
        self.fail = False
        self._quota_lock = asyncio.Lock()

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("fake Redis outage")

    async def get(self, key: str) -> bytes | None:
        self._check()
        return self.values.get(key)

    async def set(self, key: str, value: bytes, *, ex: int) -> None:
        self._check()
        self.values[key] = value
        self.expiries[key] = ex

    async def eval(self, script: str, numkeys: int, *args: object) -> list[int]:
        self._check()
        assert numkeys == 1
        assert "INCRBY" in script
        key = str(args[0])
        amount = int(args[1])
        limit = int(args[2])
        expires_at_ms = int(args[3])
        async with self._quota_lock:
            count = self.counters.get(key, 0) + amount
            self.counters[key] = count
            self.counter_expiries[key] = expires_at_ms
            ttl = max(0, expires_at_ms - int(self.clock() * 1000))
            return [int(count <= limit), count, ttl]


class FakeHealthSnapshotRedis:
    """Return byte-oriented Redis values to exercise snapshot decoding."""

    def __init__(self, state: dict[bytes, bytes], events: list[str]) -> None:
        self.state = state
        self.events = events

    async def hgetall(self, key: str) -> dict[bytes, bytes]:
        return self.state

    async def zrangebyscore(self, key: str, minimum: float, maximum: float) -> list[str]:
        return self.events

    async def eval(self, script: str, numkeys: int, *args: object) -> list:
        raise AssertionError("this snapshot fake does not execute mutations")


class BrokenRedis:
    async def get(self, key: str) -> None:
        raise ConnectionError("Redis is down")

    async def set(self, key: str, value: bytes, *, ex: int) -> None:
        raise ConnectionError("Redis is down")

    async def hgetall(self, key: str) -> dict:
        raise ConnectionError("Redis is down")

    async def zrangebyscore(self, key: str, minimum: float, maximum: float) -> list:
        raise ConnectionError("Redis is down")

    async def eval(self, script: str, numkeys: int, *args: object) -> list:
        raise ConnectionError("Redis is down")


def make_entry(tenant_id: str, request_hash: str, output: str = "response") -> CacheEntry:
    return CacheEntry(
        tenant_id=tenant_id,
        endpoint_id="endpoint-a",
        request_hash=request_hash,
        output=output,
        usage=Usage(input_tokens=11, output_tokens=7),
        data_version="data-v1",
    )


def opaque(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def test_cache_json_ttl_and_tenant_isolation() -> None:
    clock = FakeClock()
    redis = FakeRedis(clock)
    store = RedisCacheStore(redis, prefix="test:cache")
    key_a = opaque("tenant-a/request-a")
    key_b = opaque("tenant-b/request-b")
    entry_a = make_entry("tenant-a", key_a)
    entry_b = make_entry("tenant-b", key_b)

    await store.set(key_a, entry_a, 60)
    assert await store.get(key_a) == entry_a
    assert await store.get(key_b) is None
    assert await store.get(key_a, "tenant-b") is None

    physical_key = f"test:cache:{key_a}"
    assert redis.expiries[physical_key] == 60
    serialized = redis.values[physical_key].decode("utf-8")
    assert json.loads(serialized)["entry"]["output"] == "response"
    assert "raw prompt" not in serialized
    assert key_a not in key_b

    # Even an identical caller-supplied opaque key cannot cross tenants when
    # the explicit tenant-bound view is used.
    await store.for_tenant("tenant-a").set("shared", entry_a, 60)
    await store.for_tenant("tenant-b").set("shared", entry_b, 60)
    assert await store.for_tenant("tenant-a").get("shared") == entry_a
    assert await store.for_tenant("tenant-b").get("shared") == entry_b
    assert await store.get("shared") is None


async def test_memory_cache_ttl_is_explicit_and_expires() -> None:
    clock = FakeClock()
    store = InMemoryCacheStore(clock=clock, prefix="test:memory")
    entry = make_entry("tenant-a", opaque("request"))
    await store.set("key", entry, 1)
    assert await store.get("key") == entry
    clock.advance(1.01)
    assert await store.get("key") is None


async def test_cache_redis_outage_is_miss_and_write_bypass() -> None:
    clock = FakeClock()
    redis = FakeRedis(clock)
    store = RedisCacheStore(redis, prefix="test:cache")
    key = opaque("tenant-a/request")
    entry = make_entry("tenant-a", key)
    await store.set(key, entry, 30)

    redis.fail = True
    assert await store.get(key) is None
    assert await store.for_tenant("tenant-b").get(key) is None
    # A failed write is intentionally a no-op, not an exception or a memory
    # fallback that could later serve a different tenant's response.
    await store.set(key, entry, 30)


async def test_cache_corrupt_value_is_a_miss() -> None:
    clock = FakeClock()
    redis = FakeRedis(clock)
    store = RedisCacheStore(redis, prefix="test:cache")
    redis.values["test:cache:key"] = b"not json"
    assert await store.get("key") is None


async def test_breaker_threshold_open_half_open_and_success_close() -> None:
    clock = FakeClock()
    health = InMemoryHealthStore(clock=clock, window_seconds=60, open_seconds=30)
    endpoint = "endpoint-a"

    for _ in range(4):
        snapshot = await health.record_failure(endpoint, status_code=503)
        assert not snapshot.circuit_open
    assert (await health.snapshot(endpoint)).consecutive_transient_failures == 4

    snapshot = await health.record_failure(endpoint, status_code=503)
    assert snapshot.circuit_open
    assert snapshot.breaker_open
    assert snapshot.retry_after_ms == 30_000
    assert not await health.allow_request(endpoint)

    clock.advance(29)
    assert not await health.allow_request(endpoint)
    clock.advance(1)
    snapshot = await health.snapshot(endpoint)
    assert snapshot.half_open
    assert not snapshot.circuit_open

    probes = await asyncio.gather(*(health.acquire(endpoint) for _ in range(8)))
    assert sum(probe.allowed for probe in probes) == 1
    assert all(probe.half_open for probe in probes)

    closed = await health.record_success(endpoint, ttft_ms=25)
    assert not closed.circuit_open
    assert not closed.breaker_open
    assert closed.rolling_ttft_ms == 25
    assert closed.error_rate == pytest.approx(5 / 6)
    assert await health.allow_request(endpoint)


async def test_owned_probe_rejects_stale_outcomes_and_release() -> None:
    clock = FakeClock()
    health = InMemoryHealthStore(clock=clock, open_seconds=30)
    endpoint = "endpoint-a"

    ordinary = await health.acquire(endpoint, owner_id="attempt-a")
    assert ordinary.allowed and not ordinary.half_open
    for _ in range(5):
        await health.record_failure(endpoint, status_code=503, owner_id="attempt-a")
    clock.advance(30)

    probe_b = await health.acquire(endpoint, owner_id="attempt-b")
    assert probe_b.allowed and probe_b.half_open
    before = await health.snapshot(endpoint)

    stale_success = await health.record_success(endpoint, 10, owner_id="attempt-a")
    assert stale_success.probe_in_flight
    assert stale_success.half_open
    assert (
        stale_success.consecutive_transient_failures
        == before.consecutive_transient_failures
    )

    stale_failure = await health.record_failure(
        endpoint, status_code=503, retry_after_ms=60_000, owner_id="attempt-a"
    )
    assert stale_failure.circuit_open
    assert stale_failure.probe_in_flight and stale_failure.half_open
    assert stale_failure.retry_after_ms == before.retry_after_ms
    assert (
        stale_failure.consecutive_transient_failures
        == before.consecutive_transient_failures
    )

    stale_client = await health.record_client_error(endpoint, 409, owner_id="attempt-a")
    assert stale_client.probe_in_flight and stale_client.half_open
    stale_legacy = await health.record_failure(endpoint, status_code=500)
    assert stale_legacy.probe_in_flight and stale_legacy.half_open
    stale_timeout = await health.record_timeout(endpoint, owner_id="attempt-a")
    assert stale_timeout.probe_in_flight and stale_timeout.half_open

    await health.release_probe(endpoint, owner_id="attempt-a")
    assert (await health.snapshot(endpoint)).probe_in_flight
    assert not (await health.acquire(endpoint, owner_id="attempt-c")).allowed

    closed = await health.record_success(endpoint, 20, owner_id="attempt-b")
    assert not closed.probe_in_flight
    assert not closed.half_open
    assert not closed.breaker_open
    assert await health.acquire(endpoint, owner_id="attempt-c")


async def test_matching_owner_release_fences_previous_attempt() -> None:
    clock = FakeClock()
    health = InMemoryHealthStore(clock=clock, open_seconds=30)
    endpoint = "endpoint-a"
    for _ in range(5):
        await health.record_failure(endpoint, status_code=500)
    clock.advance(30)

    assert (await health.acquire(endpoint, owner_id="attempt-b")).allowed
    await health.release_probe(endpoint, owner_id="attempt-b")
    released = await health.snapshot(endpoint)
    assert released.half_open and not released.probe_in_flight

    assert (await health.acquire(endpoint, owner_id="attempt-c")).allowed
    before = await health.snapshot(endpoint)
    stale = await health.record_failure(
        endpoint, status_code=503, retry_after_ms=60_000, owner_id="attempt-b"
    )
    assert stale.probe_in_flight and stale.half_open
    assert stale.retry_after_ms == before.retry_after_ms
    assert stale.consecutive_transient_failures == before.consecutive_transient_failures

    await health.release_probe(endpoint, owner_id="attempt-c")
    assert (await health.acquire(endpoint, owner_id="attempt-d")).allowed


async def test_matching_owned_probe_failure_and_legacy_outcomes() -> None:
    clock = FakeClock()
    health = InMemoryHealthStore(clock=clock, open_seconds=30)
    endpoint = "endpoint-a"
    for _ in range(5):
        await health.record_failure(endpoint, status_code=500)
    clock.advance(30)

    assert (await health.acquire(endpoint, owner_id="attempt-b")).allowed
    reopened = await health.record_provider_failure(
        endpoint,
        RuntimeError("provider failed"),
        owner_id="attempt-b",
    )
    assert reopened.circuit_open and reopened.breaker_open
    assert not reopened.probe_in_flight

    clock.advance(30)
    assert (await health.acquire(endpoint)).allowed
    await health.release_probe(endpoint)
    assert (await health.acquire(endpoint)).allowed
    legacy_closed = await health.record_success(endpoint)
    assert not legacy_closed.breaker_open
    assert not legacy_closed.probe_in_flight


async def test_half_open_failure_reopens_breaker() -> None:
    clock = FakeClock()
    health = InMemoryHealthStore(clock=clock, open_seconds=30)
    endpoint = "endpoint-a"
    for _ in range(5):
        await health.record_failure(endpoint, status_code=500)
    clock.advance(30)
    assert (await health.acquire(endpoint)).allowed

    reopened = await health.record_failure(endpoint, status_code=502)
    assert reopened.circuit_open
    assert reopened.breaker_open
    clock.advance(29)
    assert not await health.allow_request(endpoint)
    clock.advance(1)
    assert (await health.acquire(endpoint)).allowed


async def test_retry_after_is_cooldown_and_open_duration_floor() -> None:
    clock = FakeClock()
    health = InMemoryHealthStore(clock=clock, open_seconds=30)
    endpoint = "endpoint-a"

    snapshot = await health.record_failure(
        endpoint, status_code=429, retry_after_ms=10_000
    )
    assert not snapshot.breaker_open
    assert not snapshot.circuit_open
    assert snapshot.retry_after_ms == 10_000
    assert snapshot.cooldown_active
    assert not await health.allow_request(endpoint)
    clock.advance(10)
    assert await health.allow_request(endpoint)

    # The fifth transient failure opens the breaker, but Retry-After extends
    # the normal 30-second open interval to the provider's 60-second floor.
    other = InMemoryHealthStore(clock=clock, open_seconds=30)
    for _ in range(4):
        await other.record_failure(endpoint, status_code=500)
    opened = await other.record_failure(
        endpoint, status_code=429, retry_after_ms=60_000
    )
    assert opened.circuit_open
    clock.advance(30)
    assert not await other.allow_request(endpoint)
    clock.advance(30)
    assert (await other.acquire(endpoint)).allowed


async def test_request_caused_client_errors_do_not_trip_breaker() -> None:
    clock = FakeClock()
    health = InMemoryHealthStore(clock=clock)
    endpoint = "endpoint-a"
    for status in (400, 401, 403, 404, 422):
        snapshot = await health.record_client_error(endpoint, status)
        assert not snapshot.circuit_open
        assert snapshot.consecutive_transient_failures == 0
        assert snapshot.error_rate == 0
    assert not (
        await health.record_failure(
            endpoint, status_code=400, retryable=True, error_kind="timeout"
        )
    ).circuit_open

    for _ in range(4):
        await health.record_failure(endpoint, status_code=500)
    await health.record_client_error(endpoint, 409)
    assert (await health.snapshot(endpoint)).consecutive_transient_failures == 0
    for _ in range(4):
        await health.record_failure(endpoint, status_code=500)
    assert not (await health.snapshot(endpoint)).circuit_open
    assert (await health.record_failure(endpoint, status_code=500)).circuit_open


async def test_redis_health_snapshot_decodes_rolling_windows() -> None:
    clock = FakeClock()
    events = [
        json.dumps({"at": 999, "kind": "success", "ttft_ms": 10}),
        json.dumps({"at": 998, "kind": "success", "ttft_ms": 30}),
        json.dumps({"at": 997, "kind": "transient", "ttft_ms": None}),
        json.dumps({"at": 800, "kind": "transient", "ttft_ms": None}),
    ]
    redis = FakeHealthSnapshotRedis(
        {
            b"open_until": b"1005",
            b"cooldown_until": b"0",
            b"half_open": b"0",
            b"probe": b"0",
            b"consecutive": b"5",
        },
        events,
    )
    snapshot = await RedisHealthStore(redis, clock=clock, window_seconds=60).snapshot(
        "endpoint-a"
    )
    assert snapshot.rolling_ttft_ms == 20
    assert snapshot.error_rate == pytest.approx(1 / 3)
    assert snapshot.sample_count == 3
    assert snapshot.circuit_open
    assert snapshot.retry_after_ms == 5_000
    assert snapshot.consecutive_transient_failures == 5


async def test_health_redis_loss_degrades_without_changing_facts() -> None:
    clock = FakeClock()
    health = RedisHealthStore(BrokenRedis(), clock=clock)
    snapshot = await health.snapshot("endpoint-a")
    assert snapshot.degraded
    assert not snapshot.circuit_open
    assert snapshot.as_facts() == {}
    assert await health.facts("endpoint-a") == {}
    decision = await health.acquire("endpoint-a")
    assert decision.allowed and decision.degraded
    assert (await health.record_failure("endpoint-a", status_code=500)).degraded

    facts = EndpointFacts(
        endpoint=EndpointSpec(id="endpoint-a", provider="p", model="m"),
        rolling_ttft_ms=123,
        error_rate=0.25,
    )
    assert merge_endpoint_facts(facts, snapshot) is facts


async def test_quota_fixed_window_tenant_isolation_and_atomic_limit() -> None:
    clock = FakeClock()
    redis = FakeRedis(clock)
    quota = RedisQuotaStore(redis, prefix="test:quota", window_seconds=60, clock=clock)

    first = await quota.consume("tenant-a", 2)
    second = await quota.check_and_increment("tenant-a", 2)
    third = await quota.consume("tenant-a", 2)
    assert first.allowed and second.allowed
    assert third.exceeded and third.count == 3
    assert third.retry_after_ms > 0
    assert (await quota.consume("tenant-b", 2)).allowed
    assert all("tenant-a" not in key for key in redis.counters)

    clock.advance(61)
    assert (await quota.consume("tenant-a", 2)).count == 1

    concurrent = RedisQuotaStore(
        FakeRedis(clock), prefix="test:concurrent", window_seconds=60, clock=clock
    )
    results = await asyncio.gather(
        *(concurrent.consume("tenant-a", 5) for _ in range(10))
    )
    assert sum(result.allowed for result in results) == 5


async def test_quota_fail_closed_and_api_exception_results() -> None:
    clock = FakeClock()
    redis = FakeRedis(clock)
    quota = RedisQuotaStore(
        redis,
        clock=clock,
        unavailable_code="quota_backend_unavailable",
    )
    redis.fail = True
    with pytest.raises(QuotaStoreUnavailable) as unavailable:
        await quota.enforce("tenant-a", 1)
    assert unavailable.value.code == "quota_backend_unavailable"

    redis.fail = False
    await quota.enforce("tenant-a", 1)
    with pytest.raises(QuotaExceeded) as exceeded:
        await quota.enforce("tenant-a", 1)
    assert exceeded.value.code == "quota_exceeded"
    assert exceeded.value.retry_after_ms >= 0
