"""Exact-response cache stores.

The request fingerprint is deliberately supplied by the domain layer (see
``gateway.domain.request_fingerprint``).  It is an opaque SHA-256 value which
already binds the tenant, policy, eligibility decision, data version, and
request settings.  These stores add a Redis namespace, but never derive a
fallback key from a prompt or from another tenant's entry.

``RedisCacheStore`` treats Redis as an optimization only: connection, timeout,
and decoding failures are cache misses (and writes are ignored).  It never
falls back to process memory or to a different key.  ``InMemoryCacheStore`` is
for isolated tests only; production correctness must not depend on it.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from gateway.contracts import CacheEntry, Usage

_DEFAULT_PREFIX = "llm-gateway:cache"
_CACHE_FORMAT_VERSION = 1


def _tenant_digest(tenant_id: str) -> str:
    return hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()


def _encode_entry(entry: CacheEntry) -> bytes:
    """Serialize only the contract's cache fields, never request/provider secrets."""

    if not isinstance(entry, CacheEntry):
        raise TypeError("entry must be a CacheEntry")
    if not entry.tenant_id or not entry.request_hash:
        raise ValueError("tenant_id and request_hash must be non-empty")
    if not isinstance(entry.output, str):
        raise TypeError("CacheEntry.output must be text")

    payload = {
        "version": _CACHE_FORMAT_VERSION,
        "entry": {
            "tenant_id": entry.tenant_id,
            "endpoint_id": entry.endpoint_id,
            "request_hash": entry.request_hash,
            "output": entry.output,
            "usage": {
                "input_tokens": entry.usage.input_tokens,
                "output_tokens": entry.usage.output_tokens,
            },
            "data_version": entry.data_version,
            "finish_reason": entry.finish_reason,
        },
    }
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _decode_entry(raw: Any) -> CacheEntry | None:
    """Decode an entry, treating corrupt or incompatible values as a miss."""

    if raw is None:
        return None
    try:
        if isinstance(raw, memoryview):
            raw = raw.tobytes()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if not isinstance(raw, str):
            return None
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return None
        version = payload.get("version")
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version != _CACHE_FORMAT_VERSION
        ):
            return None
        body = payload["entry"]
        if not isinstance(body, dict):
            return None
        usage = body["usage"]
        if not isinstance(usage, dict):
            return None
        input_tokens = usage["input_tokens"]
        output_tokens = usage["output_tokens"]
        if any(
            isinstance(count, bool) or not isinstance(count, int) or count < 0
            for count in (input_tokens, output_tokens)
        ):
            return None
        entry = CacheEntry(
            tenant_id=body["tenant_id"],
            endpoint_id=body["endpoint_id"],
            request_hash=body["request_hash"],
            output=body["output"],
            usage=Usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            ),
            data_version=body["data_version"],
            finish_reason=body["finish_reason"],
        )
        if (
            not isinstance(entry.tenant_id, str)
            or not entry.tenant_id
            or not isinstance(entry.endpoint_id, str)
            or not isinstance(entry.request_hash, str)
            or not entry.request_hash
            or not isinstance(entry.output, str)
            or not isinstance(entry.data_version, str)
            or not isinstance(entry.finish_reason, str)
        ):
            return None
        return entry
    except (
        AttributeError,
        KeyError,
        OverflowError,
        TypeError,
        ValueError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ):
        return None


class _BaseCacheStore:
    """Shared key scoping and failure semantics for the two store implementations."""

    def __init__(self, *, prefix: str = _DEFAULT_PREFIX) -> None:
        if not prefix or prefix.endswith(":"):
            raise ValueError("prefix must be non-empty and must not end with ':'")
        self.prefix = prefix

    def _physical_key(self, key: str, tenant_id: str | None = None) -> str:
        if not isinstance(key, str) or not key:
            raise ValueError("cache key must be a non-empty opaque string")
        prefix_with_separator = f"{self.prefix}:"
        raw_key = key[len(prefix_with_separator) :] if key.startswith(prefix_with_separator) else key
        if tenant_id is not None:
            if not tenant_id:
                raise ValueError("tenant_id must be non-empty")
            # This optional transport scope is useful when a caller has an
            # opaque key but wants the store itself to enforce tenant isolation.
            # The normal domain fingerprint remains the preferred key format.
            return f"{prefix_with_separator}t:{_tenant_digest(tenant_id)}:{raw_key}"
        return f"{prefix_with_separator}{raw_key}"

    def _embedded_tenant_digest(self, physical_key: str) -> str | None:
        prefix_with_separator = f"{self.prefix}:"
        if not physical_key.startswith(prefix_with_separator):
            return None
        parts = physical_key[len(prefix_with_separator) :].split(":", 2)
        if len(parts) == 3 and parts[0] == "t" and len(parts[1]) == 64:
            return parts[1]
        return None

    def _check_entry_scope(
        self, physical_key: str, entry: CacheEntry, tenant_id: str | None
    ) -> bool:
        if tenant_id is not None and entry.tenant_id != tenant_id:
            return False
        embedded = self._embedded_tenant_digest(physical_key)
        return embedded is None or embedded == _tenant_digest(entry.tenant_id)

    async def _read(self, key: str) -> Any:
        raise NotImplementedError

    async def _write(self, key: str, value: bytes, ttl_seconds: int) -> None:
        raise NotImplementedError

    async def get(self, key: str, tenant_id: str | None = None) -> CacheEntry | None:
        """Return an entry for this exact key, or ``None`` on any cache failure.

        ``tenant_id`` is optional for compatibility with ``CacheStore``; when
        supplied, both the physical key and the deserialized entry are checked.
        """

        physical_key = self._physical_key(key, tenant_id)
        try:
            raw = await self._read(physical_key)
        except Exception:
            # Redis is not a correctness boundary for cached responses.  In
            # particular, do not retry another tenant's key or use memory here.
            return None
        entry = _decode_entry(raw)
        if entry is None or not self._check_entry_scope(physical_key, entry, tenant_id):
            return None
        return entry

    async def set(
        self,
        key: str,
        entry: CacheEntry,
        ttl_seconds: int,
        tenant_id: str | None = None,
    ) -> None:
        """Write an entry with a TTL; Redis errors deliberately become no-ops."""

        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be a positive integer")
        physical_key = self._physical_key(key, tenant_id)
        if not self._check_entry_scope(physical_key, entry, tenant_id):
            raise ValueError("cache entry tenant does not match its key scope")
        value = _encode_entry(entry)
        try:
            await self._write(physical_key, value, ttl_seconds)
        except Exception:
            # A cache write must never turn a successful provider response into
            # a failed request, and must never mutate ledger/money state.
            return None

    def for_tenant(self, tenant_id: str) -> "_TenantCacheView":
        """Return a view which scopes even identical opaque keys by tenant."""

        if not tenant_id:
            raise ValueError("tenant_id must be non-empty")
        return _TenantCacheView(self, tenant_id)


class _TenantCacheView:
    """A small CacheStore-compatible, explicitly tenant-bound view."""

    def __init__(self, store: _BaseCacheStore, tenant_id: str) -> None:
        self._store = store
        self.tenant_id = tenant_id

    async def get(self, key: str) -> CacheEntry | None:
        return await self._store.get(key, self.tenant_id)

    async def set(self, key: str, entry: CacheEntry, ttl_seconds: int) -> None:
        return await self._store.set(key, entry, ttl_seconds, self.tenant_id)


class RedisCacheStore(_BaseCacheStore):
    """Redis-backed ``CacheStore`` using JSON values and Redis TTLs.

    The client is any ``redis.asyncio``-compatible object with ``get`` and
    ``set(name, value, ex=seconds)``.  No local fallback is installed.
    """

    def __init__(
        self,
        redis: Any | None = None,
        *,
        client: Any | None = None,
        prefix: str = _DEFAULT_PREFIX,
    ) -> None:
        super().__init__(prefix=prefix)
        self.redis = redis if redis is not None else client
        if self.redis is None:
            raise ValueError("a Redis client is required")

    async def _read(self, key: str) -> Any:
        return await self.redis.get(key)

    async def _write(self, key: str, value: bytes, ttl_seconds: int) -> None:
        await self.redis.set(key, value, ex=ttl_seconds)


class InMemoryCacheStore(_BaseCacheStore):
    """Explicit test-only in-memory cache; not a production correctness store."""

    def __init__(
        self,
        *,
        prefix: str = _DEFAULT_PREFIX,
        clock: Any = time.monotonic,
    ) -> None:
        super().__init__(prefix=prefix)
        self._clock = clock
        self._values: dict[str, tuple[float, bytes]] = {}

    async def _read(self, key: str) -> Any:
        value = self._values.get(key)
        if value is None:
            return None
        expires_at, raw = value
        if expires_at <= self._clock():
            self._values.pop(key, None)
            return None
        return raw

    async def _write(self, key: str, value: bytes, ttl_seconds: int) -> None:
        self._values[key] = (self._clock() + ttl_seconds, value)

    def clear(self) -> None:
        """Clear test state; this method is intentionally not on the Redis store."""

        self._values.clear()


# A descriptive alias for tests which prefer the shorter name.  It remains
# explicitly test-only; RedisCacheStore never delegates to it.
MemoryCacheStore = InMemoryCacheStore


__all__ = [
    "InMemoryCacheStore",
    "MemoryCacheStore",
    "RedisCacheStore",
]
