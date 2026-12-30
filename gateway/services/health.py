"""Redis-backed endpoint health windows and circuit breakers.

Health is routing telemetry, not an eligibility or ledger boundary.  If Redis
is unavailable, snapshots are marked ``degraded`` and acquisition fails open
(so an already eligible endpoint is not rejected merely because telemetry is
missing).  Quota and money state deliberately use different failure semantics.

The Redis implementation uses Lua for breaker transitions and half-open probe
acquisition.  This is important: two gateway processes must not both admit the
one recovery probe.  ``InMemoryHealthStore`` mirrors the state machine for
isolated tests; ``RedisHealthStore`` never delegates to it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from gateway.contracts import EndpointFacts

_DEFAULT_PREFIX = "llm-gateway:health"
_DEFAULT_WINDOW_SECONDS = 300.0
_DEFAULT_OPEN_SECONDS = 30.0
_DEFAULT_FAILURE_THRESHOLD = 5


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _number(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(_text(value))
    except (TypeError, ValueError, UnicodeDecodeError):
        return default


def _integer(value: Any, default: int = 0) -> int:
    try:
        return int(float(_text(value)))
    except (TypeError, ValueError, UnicodeDecodeError):
        return default


def _endpoint_digest(endpoint_id: str) -> str:
    return hashlib.sha256(endpoint_id.encode("utf-8")).hexdigest()


def _retry_ms(seconds: float) -> int | None:
    if seconds <= 0:
        return None
    return max(1, math.ceil(seconds * 1000))


@dataclass(frozen=True)
class HealthSnapshot:
    """A routing-friendly view of one endpoint's Redis health state.

    ``circuit_open`` means the breaker currently refuses ordinary requests (or
    that the single half-open probe is occupied).  A Retry-After cooldown is
    represented by ``retry_after_ms`` instead, allowing the domain router to
    report ``endpoint_cooldown`` distinctly.  An expired open interval is
    half-open and has ``circuit_open=False`` until its probe is acquired.
    """

    endpoint_id: str
    rolling_ttft_ms: float | None = None
    error_rate: float = 0.0
    circuit_open: bool = False
    retry_after_ms: int | None = None
    breaker_open: bool = False
    half_open: bool = False
    probe_in_flight: bool = False
    consecutive_transient_failures: int = 0
    sample_count: int = 0
    degraded: bool = False

    @property
    def available(self) -> bool:
        """Whether routing may consider this endpoint at this instant."""

        return not self.circuit_open and not self.retry_after_ms

    @property
    def is_open(self) -> bool:
        return self.circuit_open

    @property
    def ttft_ms(self) -> float | None:
        return self.rolling_ttft_ms

    @property
    def cooldown_active(self) -> bool:
        return self.retry_after_ms is not None and self.retry_after_ms > 0

    def as_facts(self) -> dict[str, Any]:
        """Return health fields accepted by ``EndpointFacts``.

        A degraded snapshot returns an empty mapping so a caller merging it
        cannot erase last-known facts with unknown/zero values.
        """

        if self.degraded:
            return {}
        return {
            "rolling_ttft_ms": self.rolling_ttft_ms,
            "error_rate": self.error_rate,
            "circuit_open": self.circuit_open,
            "retry_after_ms": self.retry_after_ms,
        }

    def to_dict(self) -> dict[str, Any]:
        return self.as_facts()

    def as_dict(self) -> dict[str, Any]:
        return self.as_facts()


@dataclass(frozen=True)
class HealthDecision:
    """Result of atomically asking the breaker for permission to dispatch."""

    endpoint_id: str
    allowed: bool
    retry_after_ms: int | None = None
    half_open: bool = False
    probe_in_flight: bool = False
    degraded: bool = False

    def __bool__(self) -> bool:
        return self.allowed


def _degraded_snapshot(endpoint_id: str) -> HealthSnapshot:
    # Unknown health must not become a new eligibility restriction.  Callers
    # can inspect ``degraded`` and retain their last known facts if desired.
    return HealthSnapshot(endpoint_id=endpoint_id, degraded=True)


def merge_endpoint_facts(facts: EndpointFacts, snapshot: HealthSnapshot) -> EndpointFacts:
    """Merge healthy telemetry into facts; leave facts untouched on Redis loss."""

    if snapshot.degraded or snapshot.endpoint_id != facts.endpoint.id:
        return facts
    return replace(facts, **snapshot.as_facts())


def _parse_event(value: Any) -> dict[str, Any] | None:
    try:
        if isinstance(value, memoryview):
            value = value.tobytes()
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        event = json.loads(value) if isinstance(value, str) else value
        return event if isinstance(event, dict) else None
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _build_snapshot(
    endpoint_id: str,
    state: Mapping[str, Any],
    events: list[Any],
    *,
    now: float,
    window_seconds: float,
) -> HealthSnapshot:
    open_until = _number(state.get("open_until"))
    cooldown_until = _number(state.get("cooldown_until"))
    half_open_value = _integer(state.get("half_open"))
    probe_value = _integer(state.get("probe"))
    consecutive = _integer(state.get("consecutive"))

    successes = 0
    transient_failures = 0
    ttfts: list[float] = []
    for raw_event in events:
        event = _parse_event(raw_event)
        if event is None:
            continue
        event_at = _number(event.get("at"), default=float("nan"))
        if not math.isfinite(event_at) or event_at < now - window_seconds or event_at > now:
            continue
        kind = event.get("kind")
        if kind == "success":
            successes += 1
            ttft = event.get("ttft_ms")
            if isinstance(ttft, (int, float)) and not isinstance(ttft, bool):
                if math.isfinite(float(ttft)) and float(ttft) >= 0:
                    ttfts.append(float(ttft))
        elif kind == "transient":
            transient_failures += 1

    sample_count = successes + transient_failures
    error_rate = transient_failures / sample_count if sample_count else 0.0
    rolling_ttft = sum(ttfts) / len(ttfts) if ttfts else None
    retry_after_ms = _retry_ms(max(open_until, cooldown_until) - now)

    half_open = bool(half_open_value) or (open_until > 0 and open_until <= now)
    probe_in_flight = bool(probe_value)
    # Cooldown is intentionally not folded into circuit_open; EndpointFacts
    # has a separate retry_after_ms field and the router gives it its own reason.
    circuit_open = open_until > now or (bool(half_open_value) and probe_in_flight)
    breaker_open = open_until > 0 or bool(half_open_value)

    return HealthSnapshot(
        endpoint_id=endpoint_id,
        rolling_ttft_ms=rolling_ttft,
        error_rate=error_rate,
        circuit_open=circuit_open,
        retry_after_ms=retry_after_ms,
        breaker_open=breaker_open,
        half_open=half_open,
        probe_in_flight=probe_in_flight,
        consecutive_transient_failures=consecutive,
        sample_count=sample_count,
    )


def _failure_is_transient(
    status_code: int | None,
    retryable: bool | None,
    error_kind: str | None,
) -> bool:
    kind = (error_kind or "").lower()
    if status_code == 429 or (status_code is not None and status_code >= 500):
        return True
    # A request-caused 4xx is not an endpoint health failure, even if an
    # adapter incorrectly marks it retryable or calls it a timeout.  429 was
    # handled above because it is explicitly a transient/cooldown outcome.
    if status_code is not None and 400 <= status_code < 500:
        return False
    if "timeout" in kind or "disconnect" in kind or kind in {
        "network",
        "network_error",
        "connection_error",
    }:
        return True
    if kind in {"client", "client_error", "request_error", "invalid_request"}:
        return False
    if retryable is not None:
        return retryable
    # A bare record_failure() represents a transient provider outcome.  Use
    # record_client_error() or a 4xx status for a non-transient outcome.
    return True


def _validate_ttft(ttft_ms: float | None) -> float | None:
    if ttft_ms is None:
        return None
    if isinstance(ttft_ms, bool) or not isinstance(ttft_ms, (int, float)):
        raise ValueError("ttft_ms must be a non-negative finite number or None")
    value = float(ttft_ms)
    if not math.isfinite(value) or value < 0:
        raise ValueError("ttft_ms must be a non-negative finite number or None")
    return value


def _validate_retry_after(retry_after_ms: int | None) -> float:
    if retry_after_ms is None:
        return 0.0
    if isinstance(retry_after_ms, bool) or not isinstance(retry_after_ms, (int, float)):
        raise ValueError("retry_after_ms must be non-negative")
    if not math.isfinite(float(retry_after_ms)) or retry_after_ms < 0:
        raise ValueError("retry_after_ms must be non-negative")
    return float(retry_after_ms) / 1000.0


def _event(kind: str, now: float, ttft_ms: float | None) -> str:
    # The nonce makes sorted-set members unique without putting request data in
    # Redis.  Only health measurements and a random identifier are stored.
    return json.dumps(
        {
            "at": now,
            "kind": kind,
            "nonce": uuid.uuid4().hex,
            "ttft_ms": ttft_ms,
        },
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


class _BaseHealthStore:
    def __init__(
        self,
        *,
        prefix: str = _DEFAULT_PREFIX,
        window_seconds: float = _DEFAULT_WINDOW_SECONDS,
        open_seconds: float = _DEFAULT_OPEN_SECONDS,
        failure_threshold: int = _DEFAULT_FAILURE_THRESHOLD,
        clock: Any = time.time,
    ) -> None:
        if not prefix or prefix.endswith(":"):
            raise ValueError("prefix must be non-empty and must not end with ':'")
        if window_seconds <= 0 or open_seconds <= 0:
            raise ValueError("health windows and open_seconds must be positive")
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least one")
        self.prefix = prefix
        self.window_seconds = float(window_seconds)
        self.open_seconds = float(open_seconds)
        self.failure_threshold = int(failure_threshold)
        self._clock = clock

    def _now(self) -> float:
        return float(self._clock())

    def _keys(self, endpoint_id: str) -> tuple[str, str]:
        if not endpoint_id:
            raise ValueError("endpoint_id must be non-empty")
        digest = _endpoint_digest(endpoint_id)
        return (
            f"{self.prefix}:{digest}:state",
            f"{self.prefix}:{digest}:events",
        )

    async def _snapshot(
        self, endpoint_id: str, now: float
    ) -> HealthSnapshot:
        raise NotImplementedError

    async def _acquire(
        self,
        endpoint_id: str,
        now: float,
        *,
        owner_id: str | None = None,
    ) -> HealthDecision:
        raise NotImplementedError

    async def _record(
        self,
        endpoint_id: str,
        kind: str,
        event: str | None,
        now: float,
        retry_after_seconds: float,
        *,
        owner_id: str | None = None,
    ) -> None:
        raise NotImplementedError

    async def snapshot(self, endpoint_id: str) -> HealthSnapshot:
        """Read a snapshot, degrading to unknown/available on Redis errors."""

        self._keys(endpoint_id)  # Validate programmer input, not Redis health.
        try:
            return await self._snapshot(endpoint_id, self._now())
        except Exception:
            return _degraded_snapshot(endpoint_id)

    async def get_snapshot(self, endpoint_id: str) -> HealthSnapshot:
        return await self.snapshot(endpoint_id)

    async def facts(self, endpoint_id: str) -> dict[str, Any]:
        """Return fields suitable for ``EndpointFacts`` construction/merging."""

        return (await self.snapshot(endpoint_id)).as_facts()

    async def acquire(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> HealthDecision:
        """Atomically admit a request or the single half-open recovery probe.

        Redis errors return an allowed, ``degraded`` decision.  This fails open
        only for health telemetry; it does not bypass domain eligibility.
        An ``owner_id`` is claimed only when this call acquires the probe.
        """

        self._keys(endpoint_id)
        try:
            return await self._acquire(endpoint_id, self._now(), owner_id=owner_id)
        except Exception:
            return HealthDecision(endpoint_id=endpoint_id, allowed=True, degraded=True)

    async def before_request(self, endpoint_id: str) -> HealthDecision:
        return await self.acquire(endpoint_id)

    async def allow_request(self, endpoint_id: str) -> bool:
        return (await self.acquire(endpoint_id)).allowed

    async def record_success(
        self,
        endpoint_id: str,
        ttft_ms: float | None = None,
        *,
        owner_id: str | None = None,
    ) -> HealthSnapshot:
        """Record success; only the active probe's owner may finish that probe."""

        self._keys(endpoint_id)
        validated_ttft = _validate_ttft(ttft_ms)
        now = self._now()
        try:
            await self._record(
                endpoint_id,
                "success",
                _event("success", now, validated_ttft),
                now,
                0.0,
                owner_id=owner_id,
            )
        except Exception:
            return _degraded_snapshot(endpoint_id)
        return await self.snapshot(endpoint_id)

    async def record_failure(
        self,
        endpoint_id: str,
        status_code: int | None = None,
        *,
        retryable: bool | None = None,
        retry_after_ms: int | None = None,
        ttft_ms: float | None = None,
        error_kind: str | None = None,
        owner_id: str | None = None,
    ) -> HealthSnapshot:
        """Record a provider outcome and apply the consecutive-failure breaker.

        A different owner's outcome cannot mutate an active half-open probe.

        429, 5xx, timeouts, and explicitly retryable failures are transient.
        Request-caused 4xx outcomes are neutral for error-rate purposes and
        break a consecutive transient-failure streak without opening the breaker.
        """

        self._keys(endpoint_id)
        validated_ttft = _validate_ttft(ttft_ms)
        retry_after_seconds = _validate_retry_after(retry_after_ms)
        transient = _failure_is_transient(status_code, retryable, error_kind)
        kind = "transient" if transient else "client"
        now = self._now()
        try:
            await self._record(
                endpoint_id,
                kind,
                _event(kind, now, validated_ttft) if transient else None,
                now,
                retry_after_seconds if transient else 0.0,
                owner_id=owner_id,
            )
        except Exception:
            return _degraded_snapshot(endpoint_id)
        return await self.snapshot(endpoint_id)

    async def record_client_error(
        self,
        endpoint_id: str,
        status_code: int = 400,
        *,
        owner_id: str | None = None,
    ) -> HealthSnapshot:
        if not 400 <= status_code < 500 or status_code == 429:
            raise ValueError("record_client_error requires a non-429 4xx status")
        return await self.record_failure(
            endpoint_id,
            status_code,
            retryable=False,
            error_kind="client_error",
            owner_id=owner_id,
        )

    async def record_timeout(
        self,
        endpoint_id: str,
        *,
        ttft_ms: float | None = None,
        owner_id: str | None = None,
    ) -> HealthSnapshot:
        return await self.record_failure(
            endpoint_id,
            retryable=True,
            error_kind="timeout",
            ttft_ms=ttft_ms,
            owner_id=owner_id,
        )

    async def record_provider_failure(
        self,
        endpoint_id: str,
        failure: Any,
        *,
        owner_id: str | None = None,
    ) -> HealthSnapshot:
        """Record a ``ProviderFailure``-shaped object without adapter retries."""

        code = str(getattr(failure, "code", "provider_error"))
        normalized = code.lower()
        status_code = getattr(failure, "status_code", None)
        error_kind = None
        if status_code is None:
            if normalized in {"429", "rate_limited", "rate_limit"}:
                status_code = 429
            elif "timeout" in normalized or "timed_out" in normalized:
                error_kind = "timeout"
            elif "disconnect" in normalized or "network" in normalized:
                error_kind = "network"
            elif normalized in {"500", "502", "503", "504"} or normalized.startswith("5xx"):
                status_code = int(normalized) if normalized.isdigit() else 500
            elif normalized.isdigit() and 100 <= int(normalized) <= 599:
                status_code = int(normalized)
            elif normalized in {
                "bad_request",
                "client_error",
                "invalid_request",
                "request_error",
                "unprocessable",
            }:
                error_kind = "client_error"
        return await self.record_failure(
            endpoint_id,
            status_code,
            retryable=getattr(failure, "retryable", None),
            retry_after_ms=getattr(failure, "retry_after_ms", None),
            error_kind=error_kind,
            owner_id=owner_id,
        )

    async def release_probe(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> None:
        """Release an abandoned probe if ``owner_id`` matches its owner.

        This is for cancellation before dispatch.  Normal completion should use
        record_success/record_failure so the breaker transition is recorded.
        A missing owner retains the legacy unowned-probe behavior.
        """

        self._keys(endpoint_id)
        try:
            await self._release_probe(endpoint_id, owner_id=owner_id)
        except Exception:
            # Health cleanup is best-effort for the same degradation reason as
            # reads; no eligibility or ledger state is touched.
            return None

    async def _release_probe(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> None:
        raise NotImplementedError


# Lua: acquire one ordinary request or one half-open probe.  All state checks
# and the probe transition happen in one Redis atomic operation.
_ACQUIRE_SCRIPT = r"""
local now = tonumber(ARGV[1])
local owner = ARGV[2] or ''
local open_until = tonumber(redis.call('HGET', KEYS[1], 'open_until') or '0')
local cooldown_until = tonumber(redis.call('HGET', KEYS[1], 'cooldown_until') or '0')
local half_open = tonumber(redis.call('HGET', KEYS[1], 'half_open') or '0')
local probe = tonumber(redis.call('HGET', KEYS[1], 'probe') or '0')

if half_open == 1 then
  if cooldown_until > now then
    return {0, math.ceil((cooldown_until - now) * 1000), 1, probe}
  end
  if probe == 1 then
    return {0, 0, 1, 1}
  end
  redis.call('HSET', KEYS[1],
    'probe', 1, 'probe_started_at', now, 'probe_owner', owner)
  return {1, 0, 1, 0}
end

if open_until > 0 then
  local effective_until = open_until
  if cooldown_until > effective_until then
    effective_until = cooldown_until
  end
  if now < effective_until then
    return {0, math.ceil((effective_until - now) * 1000), 0, 0}
  end
  redis.call('HSET', KEYS[1],
    'half_open', 1, 'probe', 1, 'probe_started_at', now,
    'probe_owner', owner, 'open_until', 0, 'cooldown_until', 0)
  return {1, 0, 1, 0}
end

if cooldown_until > now then
  return {0, math.ceil((cooldown_until - now) * 1000), 0, 0}
end
if cooldown_until > 0 then
  redis.call('HSET', KEYS[1], 'cooldown_until', 0)
end
return {1, 0, 0, 0}
"""


# Lua: append a rolling event and update consecutive failures/breaker state.
_RECORD_SCRIPT = r"""
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local threshold = tonumber(ARGV[3])
local open_seconds = tonumber(ARGV[4])
local kind = ARGV[5]
local event = ARGV[6]
local retry_after = tonumber(ARGV[7]) or 0
local owner = ARGV[8] or ''
local consecutive = tonumber(redis.call('HGET', KEYS[1], 'consecutive') or '0')
local half_open = tonumber(redis.call('HGET', KEYS[1], 'half_open') or '0')
local cooldown_until = tonumber(redis.call('HGET', KEYS[1], 'cooldown_until') or '0')
local probe = tonumber(redis.call('HGET', KEYS[1], 'probe') or '0')
local probe_owner = redis.call('HGET', KEYS[1], 'probe_owner') or ''
local ttl = math.ceil(window + open_seconds + retry_after + 1)

if kind ~= 'client' and event ~= '' then
  redis.call('ZADD', KEYS[2], now, event)
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - window)
end

-- A stale ordinary outcome may contribute rolling telemetry, but cannot
-- change consecutive failures, cooldowns, or another owner's active probe.
if half_open == 1 and probe == 1 and probe_owner ~= owner then
  redis.call('EXPIRE', KEYS[2], ttl)
  return {consecutive}
end

if kind == 'success' then
  redis.call('HSET', KEYS[1],
    'consecutive', 0, 'open_until', 0, 'cooldown_until', 0,
    'half_open', 0, 'probe', 0, 'probe_started_at', 0, 'probe_owner', '')
elseif kind == 'client' then
  redis.call('HSET', KEYS[1],
    'consecutive', 0, 'probe', 0, 'probe_started_at', 0, 'probe_owner', '')
  if half_open == 1 then
    redis.call('HSET', KEYS[1], 'half_open', 0, 'open_until', 0, 'cooldown_until', 0)
  end
else
  consecutive = consecutive + 1
  if retry_after > 0 and now + retry_after > cooldown_until then
    cooldown_until = now + retry_after
  end
  if half_open == 1 or consecutive >= threshold then
    local duration = open_seconds
    if retry_after > duration then
      duration = retry_after
    end
    redis.call('HSET', KEYS[1],
      'consecutive', consecutive, 'open_until', now + duration,
      'cooldown_until', cooldown_until,
      'half_open', 0, 'probe', 0, 'probe_started_at', 0, 'probe_owner', '')
  else
    redis.call('HSET', KEYS[1],
      'consecutive', consecutive, 'cooldown_until', cooldown_until,
      'probe', 0, 'probe_started_at', 0, 'probe_owner', '')
  end
end

redis.call('EXPIRE', KEYS[1], ttl)
redis.call('EXPIRE', KEYS[2], ttl)
return {consecutive}
"""

_RELEASE_PROBE_SCRIPT = r"""
local owner = ARGV[1] or ''
if tonumber(redis.call('HGET', KEYS[1], 'half_open') or '0') == 1
    and tonumber(redis.call('HGET', KEYS[1], 'probe') or '0') == 1 then
  local probe_owner = redis.call('HGET', KEYS[1], 'probe_owner') or ''
  if probe_owner == owner then
    redis.call('HSET', KEYS[1],
      'probe', 0, 'probe_started_at', 0, 'probe_owner', '')
  end
end
return {1}
"""


class RedisHealthStore(_BaseHealthStore):
    """Redis implementation of rolling health and the §8.4 breaker."""

    def __init__(
        self,
        redis: Any | None = None,
        *,
        client: Any | None = None,
        prefix: str = _DEFAULT_PREFIX,
        window_seconds: float = _DEFAULT_WINDOW_SECONDS,
        open_seconds: float = _DEFAULT_OPEN_SECONDS,
        failure_threshold: int = _DEFAULT_FAILURE_THRESHOLD,
        clock: Any = time.time,
    ) -> None:
        super().__init__(
            prefix=prefix,
            window_seconds=window_seconds,
            open_seconds=open_seconds,
            failure_threshold=failure_threshold,
            clock=clock,
        )
        self.redis = redis if redis is not None else client
        if self.redis is None:
            raise ValueError("a Redis client is required")

    async def _snapshot(self, endpoint_id: str, now: float) -> HealthSnapshot:
        state_key, events_key = self._keys(endpoint_id)
        raw_state = await self.redis.hgetall(state_key)
        # redis-py returns byte keys unless decode_responses=True.
        state = {_text(key): value for key, value in raw_state.items()}
        events = await self.redis.zrangebyscore(
            events_key,
            now - self.window_seconds,
            now,
        )
        return _build_snapshot(
            endpoint_id,
            state,
            list(events),
            now=now,
            window_seconds=self.window_seconds,
        )

    async def _acquire(
        self,
        endpoint_id: str,
        now: float,
        *,
        owner_id: str | None = None,
    ) -> HealthDecision:
        state_key, _ = self._keys(endpoint_id)
        result = await self.redis.eval(
            _ACQUIRE_SCRIPT, 1, state_key, now, owner_id or ""
        )
        allowed = bool(_integer(result[0]))
        retry_after_ms = _integer(result[1]) or None
        return HealthDecision(
            endpoint_id=endpoint_id,
            allowed=allowed,
            retry_after_ms=retry_after_ms,
            half_open=bool(_integer(result[2])),
            probe_in_flight=bool(_integer(result[3])),
        )

    async def _record(
        self,
        endpoint_id: str,
        kind: str,
        event: str | None,
        now: float,
        retry_after_seconds: float,
        *,
        owner_id: str | None = None,
    ) -> None:
        state_key, events_key = self._keys(endpoint_id)
        await self.redis.eval(
            _RECORD_SCRIPT,
            2,
            state_key,
            events_key,
            now,
            self.window_seconds,
            self.failure_threshold,
            self.open_seconds,
            kind,
            event or "",
            retry_after_seconds,
            owner_id or "",
        )

    async def _release_probe(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> None:
        state_key, _ = self._keys(endpoint_id)
        await self.redis.eval(
            _RELEASE_PROBE_SCRIPT, 1, state_key, owner_id or ""
        )


@dataclass
class _MemoryState:
    consecutive: int = 0
    open_until: float = 0.0
    cooldown_until: float = 0.0
    half_open: bool = False
    probe: bool = False
    probe_started_at: float = 0.0
    probe_owner: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)


class InMemoryHealthStore(_BaseHealthStore):
    """Test/local state machine; never used as a Redis failure fallback."""

    def __init__(
        self,
        *,
        prefix: str = _DEFAULT_PREFIX,
        window_seconds: float = _DEFAULT_WINDOW_SECONDS,
        open_seconds: float = _DEFAULT_OPEN_SECONDS,
        failure_threshold: int = _DEFAULT_FAILURE_THRESHOLD,
        clock: Any = time.time,
    ) -> None:
        super().__init__(
            prefix=prefix,
            window_seconds=window_seconds,
            open_seconds=open_seconds,
            failure_threshold=failure_threshold,
            clock=clock,
        )
        self._states: dict[str, _MemoryState] = {}
        self._lock = asyncio.Lock()

    def _state(self, endpoint_id: str) -> _MemoryState:
        return self._states.setdefault(endpoint_id, _MemoryState())

    def _prune(self, state: _MemoryState, now: float) -> None:
        state.events = [
            event
            for event in state.events
            if now - self.window_seconds <= float(event["at"]) <= now
        ]

    async def _snapshot(self, endpoint_id: str, now: float) -> HealthSnapshot:
        async with self._lock:
            state = self._state(endpoint_id)
            self._prune(state, now)
            state_map = {
                "consecutive": state.consecutive,
                "open_until": state.open_until,
                "cooldown_until": state.cooldown_until,
                "half_open": int(state.half_open),
                "probe": int(state.probe),
            }
            return _build_snapshot(
                endpoint_id,
                state_map,
                list(state.events),
                now=now,
                window_seconds=self.window_seconds,
            )

    async def _acquire(
        self,
        endpoint_id: str,
        now: float,
        *,
        owner_id: str | None = None,
    ) -> HealthDecision:
        async with self._lock:
            state = self._state(endpoint_id)
            if state.half_open:
                if state.cooldown_until > now:
                    return HealthDecision(
                        endpoint_id,
                        False,
                        _retry_ms(state.cooldown_until - now),
                        True,
                        state.probe,
                    )
                if state.probe:
                    return HealthDecision(endpoint_id, False, half_open=True, probe_in_flight=True)
                state.probe = True
                state.probe_started_at = now
                state.probe_owner = owner_id or ""
                return HealthDecision(endpoint_id, True, half_open=True)

            if state.open_until > 0:
                effective_until = max(state.open_until, state.cooldown_until)
                if now < effective_until:
                    return HealthDecision(
                        endpoint_id,
                        False,
                        _retry_ms(effective_until - now),
                    )
                state.half_open = True
                state.probe = True
                state.probe_started_at = now
                state.probe_owner = owner_id or ""
                state.open_until = 0.0
                state.cooldown_until = 0.0
                return HealthDecision(endpoint_id, True, half_open=True)

            if state.cooldown_until > now:
                return HealthDecision(
                    endpoint_id,
                    False,
                    _retry_ms(state.cooldown_until - now),
                )
            state.cooldown_until = 0.0
            return HealthDecision(endpoint_id, True)

    async def _record(
        self,
        endpoint_id: str,
        kind: str,
        event: str | None,
        now: float,
        retry_after_seconds: float,
        *,
        owner_id: str | None = None,
    ) -> None:
        async with self._lock:
            state = self._state(endpoint_id)
            if event is not None:
                parsed = _parse_event(event)
                assert parsed is not None
                state.events.append(parsed)
            self._prune(state, now)

            if state.half_open and state.probe and state.probe_owner != (owner_id or ""):
                return

            if kind == "success":
                state.consecutive = 0
                state.open_until = 0.0
                state.cooldown_until = 0.0
                state.half_open = False
                state.probe = False
                state.probe_started_at = 0.0
                state.probe_owner = ""
            elif kind == "client":
                state.consecutive = 0
                state.probe = False
                state.probe_started_at = 0.0
                state.probe_owner = ""
                if state.half_open:
                    state.half_open = False
                    state.open_until = 0.0
                    state.cooldown_until = 0.0
            else:
                state.consecutive += 1
                if retry_after_seconds > 0:
                    state.cooldown_until = max(
                        state.cooldown_until,
                        now + retry_after_seconds,
                    )
                if state.half_open or state.consecutive >= self.failure_threshold:
                    duration = max(self.open_seconds, retry_after_seconds)
                    state.open_until = now + duration
                    state.half_open = False
                    state.probe = False
                    state.probe_started_at = 0.0
                    state.probe_owner = ""
                else:
                    state.probe = False
                    state.probe_started_at = 0.0
                    state.probe_owner = ""

    async def _release_probe(
        self, endpoint_id: str, *, owner_id: str | None = None
    ) -> None:
        async with self._lock:
            state = self._state(endpoint_id)
            if (
                state.half_open
                and state.probe
                and state.probe_owner == (owner_id or "")
            ):
                state.probe = False
                state.probe_started_at = 0.0
                state.probe_owner = ""


# Short aliases are convenient for callers that think of this component as a
# breaker rather than a telemetry store; both names have identical semantics.
RedisCircuitBreaker = RedisHealthStore
InMemoryCircuitBreaker = InMemoryHealthStore


__all__ = [
    "HealthDecision",
    "HealthSnapshot",
    "InMemoryCircuitBreaker",
    "InMemoryHealthStore",
    "RedisCircuitBreaker",
    "RedisHealthStore",
    "merge_endpoint_facts",
]
