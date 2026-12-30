"""Per-tenant fixed-window request quotas backed by Redis.

The increment, expiry initialization, and limit check are one Lua operation.
Redis errors raise ``QuotaStoreUnavailable`` rather than returning an allowed
result: quota is an abuse control and therefore fails closed.  This is
intentionally different from cache/health degradation and never touches the
Postgres money ledger.
"""

from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass
from typing import Any

_DEFAULT_PREFIX = "llm-gateway:quota"
_DEFAULT_WINDOW_SECONDS = 60.0


@dataclass(frozen=True)
class QuotaResult:
    """The outcome of one atomic quota consumption attempt."""

    tenant_id: str
    allowed: bool
    count: int
    limit: int
    window_start: int
    retry_after_ms: int

    @property
    def exceeded(self) -> bool:
        return not self.allowed

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.count)

    def __bool__(self) -> bool:
        return self.allowed


class QuotaExceeded(Exception):
    """Raised by ``enforce`` when the fixed-window limit has been reached."""

    code = "quota_exceeded"

    def __init__(self, result: QuotaResult) -> None:
        self.result = result
        self.tenant_id = result.tenant_id
        self.count = result.count
        self.limit = result.limit
        self.retry_after_ms = result.retry_after_ms
        super().__init__("tenant quota exceeded")


class QuotaStoreUnavailable(Exception):
    """Raised on Redis failure; API maps ``code`` to its availability error."""

    def __init__(self, code: str = "quota_store_unavailable") -> None:
        self.code = code
        super().__init__("quota store unavailable")


# KEYS[1] is a tenant digest plus fixed-window start.  ARGV is amount, limit,
# expiry Unix milliseconds, and the original window size in milliseconds.
# PEXPIREAT makes the counter expire at the window boundary, not at the first
# request plus a full window.  PTTL also handles a pre-existing key with no TTL.
_QUOTA_SCRIPT = r"""
local value = redis.call('INCRBY', KEYS[1], ARGV[1])
if redis.call('PTTL', KEYS[1]) < 0 then
  redis.call('PEXPIREAT', KEYS[1], ARGV[3])
end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
  ttl = tonumber(ARGV[4])
end
if value > tonumber(ARGV[2]) then
  return {0, value, ttl}
end
return {1, value, ttl}
"""


class RedisQuotaStore:
    """Atomic fixed-window quota counter with fail-closed Redis semantics.

    ``consume``/``check_and_increment`` return a ``QuotaResult`` for both
    allowed and over-limit outcomes.  ``enforce`` additionally raises
    ``QuotaExceeded`` for over-limit outcomes.  Every Redis exception is
    translated to ``QuotaStoreUnavailable``; there is no memory fallback.
    """

    def __init__(
        self,
        redis: Any | None = None,
        *,
        client: Any | None = None,
        prefix: str = _DEFAULT_PREFIX,
        window_seconds: float = _DEFAULT_WINDOW_SECONDS,
        clock: Any = time.time,
        unavailable_code: str = "quota_store_unavailable",
        availability_error: str | None = None,
    ) -> None:
        if not prefix or prefix.endswith(":"):
            raise ValueError("prefix must be non-empty and must not end with ':'")
        if not math.isfinite(float(window_seconds)) or window_seconds <= 0:
            raise ValueError("window_seconds must be positive and finite")
        self.redis = redis if redis is not None else client
        if self.redis is None:
            raise ValueError("a Redis client is required")
        self.prefix = prefix
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self.unavailable_code = availability_error or unavailable_code

    def _window(
        self, tenant_id: str, window_seconds: float | None
    ) -> tuple[str, int, int, float]:
        if not tenant_id:
            raise ValueError("tenant_id must be non-empty")
        window = self.window_seconds if window_seconds is None else float(window_seconds)
        if not math.isfinite(window) or window <= 0:
            raise ValueError("window_seconds must be positive and finite")
        now = float(self._clock())
        if not math.isfinite(now):
            raise ValueError("clock must return a finite Unix timestamp")
        window_start = math.floor(now / window)
        window_end = (window_start + 1) * window
        expires_at_ms = math.ceil(window_end * 1000)
        tenant_digest = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()
        # Include the window size as well as its start so callers using
        # different configured windows can never share a counter accidentally.
        window_ms = math.ceil(window * 1000)
        key = f"{self.prefix}:{tenant_digest}:{window_ms}:{window_start}"
        return key, window_start, expires_at_ms, window

    @staticmethod
    def _validate_amount(limit: int, amount: int) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise ValueError("amount must be a positive integer")

    async def consume(
        self,
        tenant_id: str,
        limit: int,
        *,
        amount: int = 1,
        window_seconds: float | None = None,
    ) -> QuotaResult:
        """Atomically increment and return whether this request is allowed.

        Rejected requests still increment the counter, as with a conventional
        fixed-window rate limiter.  The returned count therefore can exceed the
        limit; ``remaining`` clamps it to zero.
        """

        self._validate_amount(limit, amount)
        key, window_start, expires_at_ms, window = self._window(tenant_id, window_seconds)
        try:
            raw = await self.redis.eval(
                _QUOTA_SCRIPT,
                1,
                key,
                amount,
                limit,
                expires_at_ms,
                math.ceil(window * 1000),
            )
            allowed = bool(int(raw[0]))
            count = int(raw[1])
            retry_after_ms = max(0, int(raw[2]))
        except Exception as exc:
            # Do not convert an unavailable quota store into an allow decision.
            raise QuotaStoreUnavailable(self.unavailable_code) from exc
        return QuotaResult(
            tenant_id=tenant_id,
            allowed=allowed,
            count=count,
            limit=limit,
            window_start=window_start,
            retry_after_ms=retry_after_ms,
        )

    async def check_and_increment(
        self,
        tenant_id: str,
        limit: int,
        *,
        amount: int = 1,
        window_seconds: float | None = None,
    ) -> QuotaResult:
        return await self.consume(
            tenant_id,
            limit,
            amount=amount,
            window_seconds=window_seconds,
        )

    async def enforce(
        self,
        tenant_id: str,
        limit: int,
        *,
        amount: int = 1,
        window_seconds: float | None = None,
    ) -> QuotaResult:
        """Consume quota or raise ``QuotaExceeded``/``QuotaStoreUnavailable``."""

        result = await self.consume(
            tenant_id,
            limit,
            amount=amount,
            window_seconds=window_seconds,
        )
        if not result.allowed:
            raise QuotaExceeded(result)
        return result

    async def allow(
        self,
        tenant_id: str,
        limit: int,
        *,
        amount: int = 1,
        window_seconds: float | None = None,
    ) -> bool:
        """Boolean convenience wrapper; Redis failures still raise."""

        return (
            await self.consume(
                tenant_id,
                limit,
                amount=amount,
                window_seconds=window_seconds,
            )
        ).allowed


# The counter and limiter names describe the same implementation; keeping an
# alias avoids making the API choose between two subtly different quota paths.
RedisQuotaCounter = RedisQuotaStore
RedisQuotaLimiter = RedisQuotaStore


__all__ = [
    "QuotaExceeded",
    "QuotaResult",
    "QuotaStoreUnavailable",
    "RedisQuotaCounter",
    "RedisQuotaLimiter",
    "RedisQuotaStore",
]
