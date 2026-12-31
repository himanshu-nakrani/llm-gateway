"""Application service joining policy, cache, providers, and the Postgres ledger.

The important ordering is intentional: authenticate and pin a policy, create the
request record, evaluate eligibility, only then look in the exact cache, rank,
reserve, and dispatch.  Provider adapters are called exactly once per attempt;
this module owns the single permitted pre-output retry.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import ceil
from typing import Any, AsyncIterator, Awaitable, Mapping, Sequence
from uuid import uuid4

import anyio
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from gateway.api.errors import APIError
from gateway.api.schemas import (
    AggregateListResponse,
    AggregateView,
    AttemptView,
    CacheView,
    DecisionView,
    ExclusionView,
    GenerateResponse,
    PolicyListResponse,
    PolicyView,
    PolicyWriteRequest,
    PolicyWriteResponse,
    RequestView,
    RollbackRequest,
    RouteView,
    UsageView,
)
from gateway.config import Settings
from gateway.contracts import (
    BudgetExceeded,
    BudgetStoreUnavailable,
    CacheEntry,
    CacheStore,
    DataClass,
    EndpointFacts,
    EligibilityResult,
    GenerateRequest,
    Ledger,
    PolicyDocument,
    ProviderAdapter,
    ProviderFailure,
    ProviderResult,
    Reservation,
    ResolvedPolicy,
    Usage,
)
from gateway.domain import (
    classify_server_data,
    evaluate_eligibility,
    rank_eligible,
    request_fingerprint,
    resolve_data_class,
    resolve_task_type,
)
from gateway.models import Attempt, Request, Reservation as ReservationRow, utcnow
from gateway.security import AuthContext, AuthenticationError, Authenticator, bearer_token, hash_gateway_key
from gateway.services.events import StreamEvent
from gateway.services.health import merge_endpoint_facts
from gateway.services.ledger import SettlementConflict
from gateway.services.privacy import expired, redact_text
from gateway.services.postgres import (
    IdempotencyConflict,
    PolicyNotFound,
    PostgresStore,
    RevisionConflict,
)


_MONEY_QUANTUM = Decimal("0.000000000000000001")
_ZERO = Decimal(0)
logger = logging.getLogger("gateway.services.gateway")


def _money(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _decimal(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANTUM)


def _body_hash(payload: GenerateRequest) -> str:
    canonical = json.dumps(
        payload.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _money(value)
    if isinstance(value, Usage):
        return {
            "input_tokens": value.input_tokens,
            "output_tokens": value.output_tokens,
        }
    if isinstance(value, DataClass):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _cost(price_input: Decimal, price_output: Decimal, input_tokens: int, output_tokens: int) -> Decimal:
    return _decimal(
        (Decimal(input_tokens) * price_input + Decimal(output_tokens) * price_output)
        / Decimal(1_000_000)
    )


def _provider_can_retry(error: ProviderFailure) -> bool:
    # A disconnect may have produced an unobserved completion or charge.  It
    # is never a safe pre-output retry, even if an adapter marks it retryable.
    return error.retryable and error.code in {
        "timeout",
        "rate_limited",
        "provider_unavailable",
    }


def _new_decision(policy: ResolvedPolicy, task_type: str, data_class: DataClass) -> dict[str, Any]:
    return {
        "policy": policy.name,
        "policy_revision": policy.revision,
        "task_type": task_type,
        "data_class": data_class.value,
        "eligible": [],
        "excluded": [],
        "selected_reason": None,
        "route": None,
    }


def _decision_view(document: Mapping[str, Any], row: Request | None = None) -> DecisionView:
    """Read the stored snapshot, with only a stored-row fallback for old rows."""

    excluded = document.get("excluded")
    if excluded is None and row is not None:
        excluded = [
            {"endpoint": item.endpoint_id, "reason": item.reason_code, "phase": item.phase}
            for item in row.exclusions
        ]
    return DecisionView(
        policy=str(document.get("policy", row.policy_name if row else "")),
        policy_revision=int(document.get("policy_revision", row.policy_revision if row else 0)),
        task_type=str(document.get("task_type", row.task_type if row else "general")),
        data_class=DataClass(str(document.get("data_class", row.data_class if row else "customer"))),
        eligible=list(document.get("eligible") or []),
        excluded=[
            ExclusionView(
                endpoint=str(item.get("endpoint", item.get("endpoint_id", ""))),
                reason=str(item.get("reason", item.get("reason_code", ""))),
                phase=str(item.get("phase", "eligibility")),
            )
            for item in (excluded or [])
            if isinstance(item, Mapping)
        ],
        selected_reason=document.get("selected_reason"),
    )


def _usage_view(document: Mapping[str, Any] | None) -> UsageView | None:
    if not document:
        return None
    return UsageView(
        input_tokens=document.get("input_tokens"),
        output_tokens=document.get("output_tokens"),
        estimated_reserved_usd=document.get("estimated_reserved_usd"),
        settled_usd=document.get("settled_usd"),
    )


def _usage_totals(row: Request) -> dict[str, Any]:
    attempts = list(row.attempts)
    reservations = [attempt.reservation for attempt in attempts if attempt.reservation is not None]
    settled_values = [item.settled_usd for item in reservations if item.state == "settled"]
    voided = any(item.state == "voided" for item in reservations)
    inputs = [attempt.input_tokens for attempt in attempts if attempt.input_tokens is not None]
    outputs = [attempt.output_tokens for attempt in attempts if attempt.output_tokens is not None]
    return {
        "reserved": sum((item.reserved_usd for item in reservations), _ZERO),
        "settled": (
            sum(settled_values, _ZERO)
            if settled_values
            else _ZERO
            if voided
            else None
        ),
        "input": sum(inputs) if inputs else None,
        "output": sum(outputs) if outputs else None,
    }


@dataclass
class _RequestState:
    auth: AuthContext
    payload: GenerateRequest
    idempotency_key: str | None
    request_id: str
    correlation_id: str
    trace_id: str
    policy: ResolvedPolicy
    started: float
    deadline: float
    decision: dict[str, Any]
    eligibility: EligibilityResult | None = None
    facts: dict[str, EndpointFacts] = field(default_factory=dict)
    eligible_facts: dict[str, EndpointFacts] = field(default_factory=dict)
    selected: EndpointFacts | None = None
    estimated_cost: Decimal | None = None
    price_version: int | None = None
    cache_status: str = "not_attempted"
    cache_reason: str | None = None
    fingerprint: str | None = None
    attempts: int = 0
    attempted_endpoints: set[str] = field(default_factory=set)
    recorded_exclusions: set[str] = field(default_factory=set)
    reserved_total: Decimal = _ZERO
    settled_total: Decimal | None = None
    input_total: int | None = None
    output_total: int | None = None
    output_parts: list[str] = field(default_factory=list)
    status: str = "pending"
    finish_reason: str | None = None
    terminal_code: str | None = None
    finalized: bool = False
    sse_sequence: int = 0
    current_attempt: _AttemptContext | None = None


@dataclass
class _AttemptContext:
    attempt_id: str
    ordinal: int
    fact: EndpointFacts
    reservation: Reservation | None
    started: float
    probe: bool = False
    outcome_recorded: bool = False
    health_recorded: bool = False
    outcome: str | None = None


class DatabaseAuthenticator:
    """Resolve tenant and scopes from a hashed gateway key, never from JSON."""

    def __init__(self, store: PostgresStore) -> None:
        self._store = store

    async def authenticate(self, authorization: str | None) -> AuthContext:
        token = bearer_token(authorization)
        row = await self._store.get_gateway_key_by_hash(hash_gateway_key(token))
        if row is None:
            raise AuthenticationError("invalid gateway key")
        tenant = row.tenant
        return AuthContext(
            tenant_id=row.tenant_id,
            key_id=row.id,
            scopes=frozenset(row.scopes),
            access_scope=tenant.access_scope,
            data_class=DataClass(tenant.default_data_class),
            quota_per_minute=tenant.quota_per_minute,
            logging_enabled=tenant.logging_enabled,
        )


class GatewayService:
    def __init__(
        self,
        *,
        store: PostgresStore,
        ledger: Ledger,
        cache: CacheStore,
        provider: ProviderAdapter,
        settings: Settings,
        health: Any | None = None,
        quota: Any | None = None,
        sessions: Any | None = None,
        runtime: Any | None = None,
    ) -> None:
        self.store = store
        self.ledger = ledger
        self.cache = cache
        self.provider = provider
        self.settings = settings
        self.health = health
        self.quota = quota
        self.sessions = sessions or store._sessions
        self.runtime = runtime

    async def _create_state(
        self,
        *,
        auth: AuthContext,
        payload: GenerateRequest,
        idempotency_key: str | None,
        correlation_id: str,
        trace_id: str,
        admission_started: float | None = None,
    ) -> tuple[Request | None, _RequestState | None]:
        if idempotency_key is not None:
            idempotency_key = idempotency_key.strip() or None
        started = time.monotonic() if admission_started is None else admission_started
        auth.require("generate")
        body_hash = _body_hash(payload)
        if idempotency_key is not None:
            await self.store.purge_expired_bodies(utcnow())
        if idempotency_key is not None:
            existing = await self.store.get_request_by_idempotency(auth.tenant_id, idempotency_key)
            if existing is not None:
                if existing.request_hash != body_hash:
                    raise APIError(
                        409,
                        "idempotency_conflict",
                        "Idempotency-Key was already used for a different body",
                    )
                return await self._wait_for_replay(existing, auth, idempotency_key), None

        request_id = f"req_{uuid4().hex}"
        policy = await self.store.resolve_policy(payload.policy, request_id)
        if policy is None:
            raise APIError(404, "not_found", "unknown policy")
        task_type = resolve_task_type(payload, policy)
        data_class = resolve_data_class(
            classify_server_data(payload.input, auth.data_class), payload.data_class_hint
        )
        decision = _new_decision(policy, task_type, data_class)
        try:
            row, created = await self.store.get_or_create_request(
                request_id=request_id,
                tenant_id=auth.tenant_id,
                policy_name=policy.name,
                policy_revision=policy.revision,
                task_type=task_type,
                data_class=data_class,
                idempotency_key=idempotency_key,
                request_hash=body_hash,
                correlation_id=correlation_id,
                trace_id=trace_id,
                decision_document=decision,
                status="pending",
                cache_status="not_attempted",
                cache_reason="admission_pending",
            )
        except IdempotencyConflict as exc:
            raise APIError(
                409,
                "idempotency_conflict",
                "Idempotency-Key was already used for a different body",
            ) from exc
        if not created:
            return await self._wait_for_replay(row, auth, idempotency_key), None
        state = _RequestState(
            auth=auth,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            correlation_id=correlation_id,
            trace_id=trace_id,
            policy=policy,
            started=started,
            deadline=started + payload.first_token_ms / 1000,
            decision=decision,
        )
        return None, state

    async def _wait_for_replay(
        self, row: Request, auth: AuthContext, idempotency_key: str | None
    ) -> Request:
        """Wait for the original admission, without a process-local lock."""

        if idempotency_key is None:
            return row
        terminal = {"succeeded", "failed", "interrupted"}
        deadline = time.monotonic() + self.settings.idempotency_replay_timeout_seconds
        while row.status not in terminal:
            if time.monotonic() >= deadline:
                raise APIError(
                    409,
                    "idempotency_in_progress",
                    "the original request is still in flight; retry after it completes",
                )
            await asyncio.sleep(self.settings.idempotency_poll_interval_seconds)
            refreshed = await self.store.get_request_by_idempotency(
                auth.tenant_id, idempotency_key
            )
            if refreshed is None:
                raise APIError(404, "not_found", "original request not found")
            row = refreshed
        return row

    async def _append(self, state: _RequestState, event_type: str, payload: Mapping[str, Any]) -> None:
        await self.store.append_event(
            request_id=state.request_id,
            event_type=event_type,
            payload=_json_safe(payload),
            trace_id=state.trace_id,
        )

    async def _save_decision(self, state: _RequestState) -> None:
        # Keep one current reason per endpoint in the stored snapshot.  A new
        # winner must not retain its former loser reason; the outbox retains
        # the earlier phases for audit.
        selected_id = state.selected.endpoint.id if state.selected else None
        normalized: list[dict[str, Any]] = []
        positions: dict[str, int] = {}
        for raw in state.decision.get("excluded", []):
            item = dict(raw)
            endpoint = str(item.get("endpoint", ""))
            if not endpoint or endpoint == selected_id:
                continue
            if endpoint in positions:
                normalized[positions[endpoint]] = item
            else:
                positions[endpoint] = len(normalized)
                normalized.append(item)
        state.decision["excluded"] = normalized
        row = await self.store.update_request(
            request_id=state.request_id,
            tenant_id=state.auth.tenant_id,
            decision_document=state.decision,
        )
        if row is None:
            raise APIError(404, "not_found", "request record is unavailable")

    async def _record_exclusions(self, state: _RequestState) -> None:
        # The relational table has one row per endpoint by specification.  The
        # complete phase history remains in decision_document and the outbox;
        # never rewrite an earlier exclusion during a fallback.
        for item in state.decision.get("excluded", []):
            endpoint = str(item.get("endpoint", ""))
            if not endpoint or endpoint in state.recorded_exclusions:
                continue
            await self.store.record_exclusion(
                request_id=state.request_id,
                endpoint_id=endpoint,
                reason_code=str(item.get("reason", "")),
                phase=str(item.get("phase", "eligibility")),
            )
            state.recorded_exclusions.add(endpoint)

    async def _prepare(self, state: _RequestState) -> None:
        if self._remaining_ms(state) <= 0:
            raise APIError(
                503,
                "no_eligible_endpoint_available",
                "first-token deadline exceeded during admission",
                reasons=[{"endpoint": "", "reason": "deadline_exceeded"}],
            )
        await self._append(
            state,
            "request.admitted",
            {
                "policy": state.policy.name,
                "policy_revision": state.policy.revision,
                "task_type": state.decision["task_type"],
                "data_class": state.decision["data_class"],
            },
        )
        try:
            facts = await self.store.get_endpoint_facts()
        except Exception as exc:
            raise APIError(503, "policy_store_unavailable", "policy store is unavailable") from exc
        state.facts = facts
        state.eligibility = evaluate_eligibility(
            state.payload,
            state.policy,
            list(facts.values()),
            classify_server_data(state.payload.input, state.auth.data_class),
        )
        state.decision["task_type"] = state.eligibility.task_type
        state.decision["data_class"] = state.eligibility.data_class.value
        state.decision["eligible"] = [fact.endpoint.id for fact in state.eligibility.eligible]
        state.decision["excluded"] = [
            {"endpoint": item.endpoint_id, "reason": item.reason_code, "phase": item.phase}
            for item in state.eligibility.excluded
        ]
        await self._save_decision(state)
        await self._record_exclusions(state)
        await self._append(
            state,
            "eligibility.completed",
            {
                "eligible": state.decision["eligible"],
                "excluded": state.decision["excluded"],
                "input_tokens": state.eligibility.input_tokens,
            },
        )
        if not state.eligibility.eligible:
            reasons = state.decision["excluded"]
            if reasons and all(item["reason"] == "context_too_long" for item in reasons):
                raise APIError(422, "unprocessable", "context exceeds every endpoint", reasons=reasons)
            raise APIError(403, "policy_denied", "no endpoint is eligible under policy", reasons=reasons)
        await self._enforce_quota(state)

    async def _enforce_quota(self, state: _RequestState) -> None:
        if self.quota is None:
            return
        try:
            async with asyncio.timeout(self._remaining_seconds(state)):
                await self.quota.enforce(state.auth.tenant_id, state.auth.quota_per_minute)
        except APIError:
            raise
        except TimeoutError as exc:
            raise APIError(503, "quota_store_unavailable", "quota store is unavailable") from exc
        except Exception as exc:
            code = getattr(exc, "code", "quota_exceeded")
            if code == "quota_exceeded":
                raise APIError(429, "quota_exceeded", "tenant quota exceeded") from exc
            raise APIError(503, str(code), "quota store is unavailable") from exc

    def _cache_view(self, tenant_id: str) -> CacheStore:
        view = getattr(self.cache, "for_tenant", None)
        return view(tenant_id) if callable(view) else self.cache

    async def _write_cache(self, state: _RequestState, entry: CacheEntry) -> None:
        if state.fingerprint is None:
            return
        try:
            await self._cache_view(state.auth.tenant_id).set(
                state.fingerprint,
                entry,
                state.policy.document.cache.ttl_seconds,
            )
        except Exception:
            # Cache writes are an optimization; a successful provider response
            # must not be turned into a failure by Redis unavailability.
            return None

    async def _route(self, state: _RequestState) -> CacheEntry | None:
        assert state.eligibility is not None
        document = state.policy.document
        eligible_ids = [fact.endpoint.id for fact in state.eligibility.eligible]
        cache_entry: CacheEntry | None = None
        if not document.cache.enabled:
            state.cache_status, state.cache_reason = "bypassed", "cache_disabled"
        elif state.eligibility.data_class != DataClass.PUBLIC:
            state.cache_status, state.cache_reason = "bypassed", "data_class_not_cacheable"
        elif any(tool.side_effect for tool in state.payload.tools):
            state.cache_status, state.cache_reason = "bypassed", "tool_side_effects"
        elif document.cache.deterministic_only and not (
            state.payload.temperature == 0 or state.payload.seed is not None
        ):
            state.cache_status, state.cache_reason = "bypassed", "non_deterministic_request"
        else:
            state.fingerprint = request_fingerprint(
                tenant_id=state.auth.tenant_id,
                access_scope=state.auth.access_scope,
                request=state.payload,
                policy=state.policy,
                data_class=state.eligibility.data_class,
                eligible_endpoint_ids=eligible_ids,
                eligible_endpoints=[
                    fact.endpoint for fact in state.eligibility.eligible
                ],
            )
            try:
                async with asyncio.timeout(self._remaining_seconds(state)):
                    candidate = await self._cache_view(state.auth.tenant_id).get(
                        state.fingerprint
                    )
            except Exception:
                candidate = None
                state.cache_status, state.cache_reason = "bypassed", "cache_unavailable"
            else:
                if (
                    candidate is not None
                    and candidate.tenant_id == state.auth.tenant_id
                    and candidate.request_hash == state.fingerprint
                    and candidate.data_version == document.cache.data_version
                    and candidate.endpoint_id in eligible_ids
                ):
                    cache_entry = candidate
                    state.cache_status, state.cache_reason = "hit", None
                else:
                    state.cache_status, state.cache_reason = "miss", None

        self._remaining_seconds(state)
        await self.store.update_request(
            request_id=state.request_id,
            tenant_id=state.auth.tenant_id,
            cache_status=state.cache_status,
            cache_reason=state.cache_reason,
        )
        if cache_entry is not None:
            state.selected = state.facts[cache_entry.endpoint_id]
            state.decision["selected_reason"] = "exact_cache_hit"
            state.decision["route"] = {
                "endpoint": state.selected.endpoint.id,
                "model": state.selected.endpoint.model,
            }
            await self._save_decision(state)
            await self._append(
                state,
                "cache.hit",
                {"endpoint": cache_entry.endpoint_id, "data_version": cache_entry.data_version},
            )
            return cache_entry

        await self._append(state, f"cache.{state.cache_status}", {"reason": state.cache_reason})
        for endpoint_id in eligible_ids:
            if self.health is not None:
                try:
                    async with asyncio.timeout(self._remaining_seconds(state)):
                        snapshot = await self.health.snapshot(endpoint_id)
                except Exception:
                    # Health is telemetry; retain last-known facts on a bounded
                    # timeout or store failure rather than adding an eligibility rule.
                    pass
                else:
                    state.facts[endpoint_id] = merge_endpoint_facts(
                        state.facts[endpoint_id], snapshot
                    )
            state.eligible_facts[endpoint_id] = state.facts[endpoint_id]
        self._remaining_seconds(state)
        eligibility = replace(
            state.eligibility,
            eligible=tuple(state.eligible_facts[endpoint_id] for endpoint_id in eligible_ids),
        )
        ranking_request = state.payload.model_copy(
            update={"first_token_ms": max(1, self._remaining_ms(state))}
        )
        routing = rank_eligible(ranking_request, state.policy, eligibility)
        state.decision["excluded"] = [
            {"endpoint": item.endpoint_id, "reason": item.reason_code, "phase": item.phase}
            for item in routing.excluded
        ]
        if routing.selected is None:
            await self._save_decision(state)
            await self._record_exclusions(state)
            reasons = state.decision["excluded"]
            availability = {"circuit_open", "endpoint_cooldown", "deadline_risk"}
            if any(item["reason"] in availability for item in reasons):
                raise APIError(
                    503,
                    "no_eligible_endpoint_available",
                    "no eligible endpoint is currently available",
                    reasons=reasons,
                )
            raise APIError(403, "policy_denied", "no endpoint clears policy routing floors", reasons=reasons)

        state.selected = routing.selected
        state.estimated_cost = routing.estimated_cost
        state.price_version = routing.price_version
        state.decision["selected_reason"] = routing.selected_reason
        state.decision["route"] = {
            "endpoint": routing.selected.endpoint.id,
            "model": routing.selected.endpoint.model,
        }
        await self._save_decision(state)
        await self._record_exclusions(state)
        await self._append(
            state,
            "route.selected",
            {
                "endpoint": routing.selected.endpoint.id,
                "reason": routing.selected_reason,
                "estimated_cost_usd": routing.estimated_cost,
                "price_version": routing.price_version,
                "excluded": state.decision["excluded"],
            },
        )
        return None

    def _estimate(self, state: _RequestState, fact: EndpointFacts) -> Decimal:
        assert state.eligibility is not None and fact.price is not None
        return _cost(
            fact.price.input_per_mtok,
            fact.price.output_per_mtok,
            state.eligibility.input_tokens,
            state.payload.max_output_tokens,
        )

    async def _void_before_dispatch(
        self, state: _RequestState, attempt: _AttemptContext, *, reason: str
    ) -> None:
        """Release an unused reservation and terminally record its attempt."""

        # Acquisition may have committed just before the deadline expired.
        # Release that owned probe before marking health handling complete.
        await self._release_abandoned_probe(attempt)
        await self.ledger.void(attempt_id=attempt.attempt_id, reason=reason)
        if state.settled_total is None:
            state.settled_total = _ZERO
        await self.store.record_attempt(
            attempt_id=attempt.attempt_id,
            request_id=state.request_id,
            ordinal=attempt.ordinal,
            endpoint_id=attempt.fact.endpoint.id,
            outcome="endpoint_unavailable",
            latency_ms=int((time.monotonic() - attempt.started) * 1000),
            failure_code="no_eligible_endpoint_available",
        )
        attempt.outcome = "endpoint_unavailable"
        attempt.outcome_recorded = True
        attempt.health_recorded = True
        attempt.probe = False

    async def _begin_attempt(self, state: _RequestState) -> _AttemptContext | None:
        if self._remaining_ms(state) <= 0:
            raise APIError(
                503,
                "no_eligible_endpoint_available",
                "first-token deadline exceeded before dispatch",
                reasons=[{"endpoint": state.selected.endpoint.id if state.selected else "", "reason": "deadline_exceeded"}],
            )
        fact = state.selected
        if fact is None or fact.price is None:
            raise APIError(503, "no_eligible_endpoint_available", "no route is available")
        ordinal = state.attempts
        state.attempts += 1
        attempt = _AttemptContext(
            attempt_id=f"att_{uuid4().hex}",
            ordinal=ordinal,
            fact=fact,
            reservation=None,
            started=time.monotonic(),
        )
        # Track before the first await so retry-gap cancellation cannot clean
        # up the previous attempt or lose this attempt's reservation/probe.
        state.current_attempt = attempt
        await self.store.record_attempt(
            attempt_id=attempt.attempt_id,
            request_id=state.request_id,
            ordinal=ordinal,
            endpoint_id=fact.endpoint.id,
            outcome="pending",
        )
        amount = self._estimate(state, fact)
        try:
            reservation = await self.ledger.reserve(
                tenant_id=state.auth.tenant_id,
                period=state.policy.document.budget_period,
                request_id=state.request_id,
                attempt_id=attempt.attempt_id,
                amount=amount,
                price_version=fact.price.version,
            )
        except BudgetExceeded as exc:
            await self.store.record_attempt(
                attempt_id=attempt.attempt_id,
                request_id=state.request_id,
                ordinal=ordinal,
                endpoint_id=fact.endpoint.id,
                outcome="budget_exceeded",
                failure_code="budget_exceeded",
            )
            attempt.outcome = "budget_exceeded"
            attempt.outcome_recorded = True
            raise APIError(429, "budget_exceeded", "tenant budget exceeded") from exc
        except BudgetStoreUnavailable as exc:
            reconciled = await self._reconcile_uncertain_attempt(
                state, attempt, "budget_store_unavailable"
            )
            if not reconciled:
                await self.store.record_attempt(
                    attempt_id=attempt.attempt_id,
                    request_id=state.request_id,
                    ordinal=ordinal,
                    endpoint_id=fact.endpoint.id,
                    outcome="budget_store_unavailable",
                    failure_code="budget_store_unavailable",
                )
                attempt.outcome = "budget_store_unavailable"
                attempt.outcome_recorded = True
            raise APIError(503, "budget_store_unavailable", "budget store is unavailable") from exc
        attempt.reservation = reservation
        state.reserved_total += reservation.reserved_usd
        state.attempted_endpoints.add(fact.endpoint.id)
        admission = None

        if self.health is not None:
            # Optimistically mark potential ownership before the await. If the
            # acquire commits but its response is cancelled, cleanup can release
            # exactly this attempt's probe; non-owners are no-ops in the store.
            attempt.probe = True
            try:
                try:
                    async with asyncio.timeout(self._remaining_seconds(state)):
                        admission = await self.health.acquire(
                            fact.endpoint.id, owner_id=attempt.attempt_id
                        )
                except APIError:
                    raise
                except Exception:
                    admission = None
                self._remaining_seconds(state)
            except APIError as exc:
                if exc.code == "no_eligible_endpoint_available":
                    await self._void_before_dispatch(
                        state, attempt, reason="deadline_exceeded_before_dispatch"
                    )
                raise
            if admission is not None and not admission.allowed:
                await self._void_before_dispatch(
                    state, attempt, reason="endpoint_unavailable_before_dispatch"
                )
                return None
        attempt.probe = bool(
            admission is not None and admission.allowed and admission.half_open
        )
        try:
            await self.store.record_attempt(
                attempt_id=attempt.attempt_id,
                request_id=state.request_id,
                ordinal=ordinal,
                endpoint_id=fact.endpoint.id,
                outcome="dispatched",
            )
            await self._append(
                state,
                "attempt.reserved",
                {
                    "attempt_id": attempt.attempt_id,
                    "ordinal": ordinal,
                    "endpoint": fact.endpoint.id,
                    "reserved_usd": reservation.reserved_usd,
                    "price_version": reservation.price_version,
                },
            )
        except BaseException:
            await self._run_cleanup(
                self._release_abandoned_probe(attempt), state.request_id
            )
            raise
        attempt.started = time.monotonic()
        return attempt

    async def _run_cleanup(self, operation: Awaitable[None], request_id: str) -> None:
        """Finish disconnect cleanup despite repeated parent cancellation."""

        with anyio.move_on_after(
            self.settings.cancellation_cleanup_timeout_seconds, shield=True
        ) as scope:
            await operation
        if scope.cancel_called:
            logger.error("cancellation cleanup timed out for request %s", request_id)

    async def _cancel_admission(self, *, auth: AuthContext, correlation_id: str) -> None:
        """Finalize a newly inserted row if cancellation preceded state return."""

        row = await self.store.get_request_by_correlation_id(
            correlation_id, tenant_id=auth.tenant_id
        )
        if row is None or row.status != "pending":
            return
        totals = _usage_totals(row)
        document = dict(row.decision_document or {})
        usage = {
            "input_tokens": totals["input"],
            "output_tokens": totals["output"],
            "estimated_reserved_usd": _money(totals["reserved"]),
            "settled_usd": _money(totals["settled"]),
        }
        document["terminal_code"] = "cancelled"
        document["usage"] = usage
        updated = await self.store.update_request(
            request_id=row.id,
            tenant_id=auth.tenant_id,
            expected_status="pending",
            status="failed",
            failure_code="cancelled",
            completed_at=utcnow(),
            decision_document=document,
        )
        if updated is None:
            return
        await self.store.append_event(
            request_id=row.id,
            event_type="request.failed",
            payload={"status": "failed", "failure_code": "cancelled", "usage": usage},
            trace_id=row.trace_id or correlation_id,
        )

    async def _cleanup_cancellation(
        self, state: _RequestState, *, visible: bool
    ) -> None:
        if state.current_attempt is not None:
            operation = self._cancel_attempt(
                state, state.current_attempt, visible=visible
            )
        elif not state.finalized and visible:
            state.terminal_code = "cancelled"
            operation = self._complete(
                state,
                "interrupted",
                output="".join(state.output_parts),
                failure_code="cancelled",
            )
        elif not state.finalized:
            operation = self._ensure_failed(state, "cancelled")
        else:
            return
        await self._run_cleanup(operation, state.request_id)

    async def _cleanup_unadmitted_cancellation(
        self, *, auth: AuthContext, correlation_id: str
    ) -> None:
        await self._run_cleanup(
            self._cancel_admission(auth=auth, correlation_id=correlation_id),
            correlation_id,
        )

    async def _release_abandoned_probe(self, attempt: _AttemptContext) -> None:
        if attempt.probe and not attempt.health_recorded and self.health is not None:
            attempt.health_recorded = True
            await self.health.release_probe(
                attempt.fact.endpoint.id, owner_id=attempt.attempt_id
            )

    async def _close_provider_stream(self, stream: Any) -> None:
        close = getattr(stream, "aclose", None)
        if not callable(close):
            return
        try:
            with anyio.CancelScope(shield=True):
                await close()
        except Exception:
            # Provider cleanup must not replace an already determined outcome.
            logger.warning("provider stream cleanup failed", exc_info=True)

    def _refresh_usage(self, state: _RequestState, row: Request) -> None:
        totals = _usage_totals(row)
        state.reserved_total = totals["reserved"]
        state.settled_total = totals["settled"]
        state.input_total = totals["input"]
        state.output_total = totals["output"]

    async def _reconcile_uncertain_attempt(
        self, state: _RequestState, attempt: _AttemptContext, code: str
    ) -> bool:
        """Reload committed ledger state after an ambiguous store failure."""

        row = await self.store.get_request(
            state.request_id, tenant_id=state.auth.tenant_id
        )
        if row is None:
            return False
        self._refresh_usage(state, row)
        persisted = next(
            (item for item in row.attempts if item.id == attempt.attempt_id), None
        )
        if persisted is None or persisted.reservation is None:
            return False
        latency_ms = int((time.monotonic() - attempt.started) * 1000)
        await self.store.record_attempt(
            attempt_id=attempt.attempt_id,
            request_id=state.request_id,
            ordinal=attempt.ordinal,
            endpoint_id=attempt.fact.endpoint.id,
            outcome="reconciliation_required",
            latency_ms=latency_ms,
            input_tokens=persisted.input_tokens,
            output_tokens=persisted.output_tokens,
            cost_usd=persisted.cost_usd,
            failure_code=code,
        )
        attempt.outcome = "reconciliation_required"
        attempt.outcome_recorded = True
        await self._append(
            state,
            "attempt.reconciliation_required",
            {
                "attempt_id": attempt.attempt_id,
                "endpoint": attempt.fact.endpoint.id,
                "reason": code,
                "reservation_state": persisted.reservation.state,
            },
        )
        return True

    async def _cancel_attempt(
        self, state: _RequestState, attempt: _AttemptContext, *, visible: bool
    ) -> None:
        if state.finalized:
            await self._release_abandoned_probe(attempt)
            return
        await self._release_abandoned_probe(attempt)
        row = await self.store.get_request(state.request_id, tenant_id=state.auth.tenant_id)
        if row is not None:
            self._refresh_usage(state, row)
        persisted = next(
            (item for item in row.attempts if item.id == attempt.attempt_id),
            None,
        ) if row is not None else None

        if persisted is not None and persisted.outcome not in {"pending", "reserved", "dispatched"}:
            # The database already has a terminal provider outcome.  Preserve
            # it and only finish the request metadata from the captured output.
            attempt.outcome = persisted.outcome
            attempt.outcome_recorded = True
            status = (
                "succeeded"
                if persisted.outcome in {"succeeded", "completed_usage_unknown"}
                else "interrupted"
                if visible or persisted.outcome == "interrupted"
                else "failed"
            )
            state.terminal_code = persisted.failure_code
            await self._complete(
                state,
                status,
                output="".join(state.output_parts),
                failure_code=persisted.failure_code,
            )
            return

        if persisted is not None and persisted.reservation is not None:
            # Reservation or settlement may have committed just before
            # cancellation.  Never rewrite that accounting as a zero-charge
            # cancellation; make the uncertainty explicit for reconciliation.
            await self.store.record_attempt(
                attempt_id=attempt.attempt_id,
                request_id=state.request_id,
                ordinal=attempt.ordinal,
                endpoint_id=attempt.fact.endpoint.id,
                outcome="reconciliation_required",
                failure_code="reconciliation_required",
                input_tokens=persisted.input_tokens,
                output_tokens=persisted.output_tokens,
                cost_usd=persisted.cost_usd,
            )
            attempt.outcome = "reconciliation_required"
            attempt.outcome_recorded = True
            state.terminal_code = "reconciliation_required"
            await self._append(
                state,
                "attempt.reconciliation_required",
                {"attempt_id": attempt.attempt_id, "endpoint": attempt.fact.endpoint.id},
            )
            await self._complete(
                state,
                "interrupted" if visible else "failed",
                output="".join(state.output_parts),
                failure_code="reconciliation_required",
            )
            return

        if attempt.outcome_recorded:
            status = (
                "succeeded"
                if attempt.outcome in {"succeeded", "completed_usage_unknown"}
                else "interrupted"
                if visible or attempt.outcome == "interrupted"
                else "failed"
            )
            await self._complete(
                state,
                status,
                output="".join(state.output_parts),
                failure_code=None if status == "succeeded" else attempt.outcome,
            )
            return

        await self.store.record_attempt(
            attempt_id=attempt.attempt_id,
            request_id=state.request_id,
            ordinal=attempt.ordinal,
            endpoint_id=attempt.fact.endpoint.id,
            outcome="cancelled",
            latency_ms=int((time.monotonic() - attempt.started) * 1000),
            failure_code="cancelled",
        )
        attempt.outcome = "cancelled"
        attempt.outcome_recorded = True
        state.terminal_code = "cancelled"
        await self._append(
            state,
            "attempt.cancelled",
            {"attempt_id": attempt.attempt_id, "endpoint": attempt.fact.endpoint.id},
        )
        if visible:
            await self._complete(
                state,
                "interrupted",
                output="".join(state.output_parts),
                failure_code="cancelled",
            )
        else:
            await self._ensure_failed(state, "cancelled")

    def _remaining_ms(self, state: _RequestState) -> int:
        return max(0, int((state.deadline - time.monotonic()) * 1000))

    def _remaining_seconds(self, state: _RequestState) -> float:
        remaining_ms = self._remaining_ms(state)
        if remaining_ms <= 0:
            endpoint_id = state.selected.endpoint.id if state.selected else ""
            raise APIError(
                503,
                "no_eligible_endpoint_available",
                "first-token deadline exceeded during admission",
                reasons=[{"endpoint": endpoint_id, "reason": "deadline_exceeded"}],
            )
        return remaining_ms / 1000

    def _retry_allowed(self, state: _RequestState, *, retryable: bool) -> bool:
        return (
            retryable
            and state.attempts <= state.policy.document.retry_budget
            and not any(tool.side_effect for tool in state.payload.tools)
            and self._remaining_ms(state) > 0
        )

    async def _retry_route(self, state: _RequestState, reason: str) -> bool:
        assert state.eligibility is not None
        failed_endpoint = state.selected.endpoint.id if state.selected else None
        remaining = [
            fact
            for endpoint_id, fact in state.eligible_facts.items()
            if endpoint_id not in state.attempted_endpoints
        ]
        if not remaining:
            return False
        request = state.payload.model_copy(
            update={"first_token_ms": max(1, self._remaining_ms(state))}
        )
        eligibility = replace(state.eligibility, eligible=tuple(remaining))
        routing = rank_eligible(request, state.policy, eligibility)
        if routing.selected is None:
            return False
        if failed_endpoint:
            state.decision.setdefault("excluded", []).append(
                {"endpoint": failed_endpoint, "reason": reason, "phase": "attempt"}
            )
        state.selected = routing.selected
        state.estimated_cost = routing.estimated_cost
        state.price_version = routing.price_version
        state.decision["selected_reason"] = routing.selected_reason
        state.decision["route"] = {
            "endpoint": routing.selected.endpoint.id,
            "model": routing.selected.endpoint.model,
        }
        for item in routing.excluded:
            state.decision.setdefault("excluded", []).append(
                {"endpoint": item.endpoint_id, "reason": item.reason_code, "phase": item.phase}
            )
        await self._save_decision(state)
        await self._record_exclusions(state)
        await self._append(
            state,
            "route.retry",
            {"endpoint": routing.selected.endpoint.id, "previous_endpoint": failed_endpoint},
        )
        return True

    async def _finish_attempt(
        self,
        state: _RequestState,
        attempt: _AttemptContext,
        *,
        outcome: str,
        usage: Usage | None,
        ttft_ms: int | None,
        failure_code: str | None = None,
        provider_request_id: str | None = None,
        event_type: str = "attempt.completed",
    ) -> Decimal | None:
        actual: Decimal | None = None
        if usage is not None:
            price = attempt.fact.price
            assert price is not None
            actual = _cost(
                price.input_per_mtok,
                price.output_per_mtok,
                usage.input_tokens,
                usage.output_tokens,
            )
            try:
                settled = await self.ledger.settle(
                    attempt_id=attempt.attempt_id,
                    actual=actual,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                )
            except BudgetStoreUnavailable:
                await self._reconcile_uncertain_attempt(
                    state, attempt, "budget_store_unavailable"
                )
                raise
            except SettlementConflict as exc:
                latency_ms = int((time.monotonic() - attempt.started) * 1000)
                await self.store.record_attempt(
                    attempt_id=attempt.attempt_id,
                    request_id=state.request_id,
                    ordinal=attempt.ordinal,
                    endpoint_id=attempt.fact.endpoint.id,
                    outcome="reconciliation_required",
                    failure_code="charge_exceeds_reservation",
                    ttft_ms=ttft_ms,
                    latency_ms=latency_ms,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cost_usd=actual,
                )
                attempt.outcome = "reconciliation_required"
                attempt.outcome_recorded = True
                state.input_total = (
                    usage.input_tokens
                    if state.input_total is None
                    else state.input_total + usage.input_tokens
                )
                state.output_total = (
                    usage.output_tokens
                    if state.output_total is None
                    else state.output_total + usage.output_tokens
                )
                await self._append(
                    state,
                    "attempt.reconciliation_required",
                    {
                        "attempt_id": attempt.attempt_id,
                        "endpoint": attempt.fact.endpoint.id,
                        "reason": "charge_exceeds_reservation",
                        "usage": usage,
                        "reported_cost_usd": actual,
                    },
                )
                raise APIError(
                    503,
                    "provider_unavailable",
                    "provider charge requires reconciliation",
                    reasons=[{"endpoint": attempt.fact.endpoint.id, "reason": "charge_exceeds_reservation"}],
                ) from exc
            actual = settled.settled_usd
            state.settled_total = actual if state.settled_total is None else state.settled_total + actual
            state.input_total = usage.input_tokens if state.input_total is None else state.input_total + usage.input_tokens
            state.output_total = usage.output_tokens if state.output_total is None else state.output_total + usage.output_tokens
        latency_ms = int((time.monotonic() - attempt.started) * 1000)
        await self.store.record_attempt(
            attempt_id=attempt.attempt_id,
            request_id=state.request_id,
            ordinal=attempt.ordinal,
            endpoint_id=attempt.fact.endpoint.id,
            outcome=outcome,
            ttft_ms=ttft_ms,
            latency_ms=latency_ms,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            cost_usd=actual,
            provider_request_id=provider_request_id,
            failure_code=failure_code,
        )
        attempt.outcome = outcome
        attempt.outcome_recorded = True
        await self._append(
            state,
            event_type,
            {
                "attempt_id": attempt.attempt_id,
                "ordinal": attempt.ordinal,
                "endpoint": attempt.fact.endpoint.id,
                "outcome": outcome,
                "ttft_ms": ttft_ms,
                "latency_ms": latency_ms,
                "usage": usage,
                "cost_usd": actual,
                "failure_code": failure_code,
            },
        )
        return actual

    async def _failed_attempt(
        self,
        state: _RequestState,
        attempt: _AttemptContext,
        error: ProviderFailure,
        *,
        visible: bool,
        ttft_ms: int | None,
    ) -> None:
        outcome = "interrupted" if visible else (
            "rate_limited" if error.code == "rate_limited" else error.code
        )
        if error.usage is not None:
            await self._finish_attempt(
                state,
                attempt,
                outcome=outcome,
                usage=error.usage,
                ttft_ms=ttft_ms,
                failure_code=error.code,
                event_type="attempt.failed",
            )
        else:
            # Explicit provider rejections are known zero-charge outcomes only
            # before visible output. Timeout/disconnect and every post-output
            # outcome without usage remain held for reconciliation.
            explicit_rejection = bool(getattr(error, "explicit_rejection", False))
            if not visible and (
                explicit_rejection or error.code in {"rate_limited", "provider_unavailable"}
            ):
                await self.ledger.void(
                    attempt_id=attempt.attempt_id, reason="provider_rejected_before_output"
                )
                if state.settled_total is None:
                    state.settled_total = _ZERO
            await self.store.record_attempt(
                attempt_id=attempt.attempt_id,
                request_id=state.request_id,
                ordinal=attempt.ordinal,
                endpoint_id=attempt.fact.endpoint.id,
                outcome=outcome,
                ttft_ms=ttft_ms,
                latency_ms=int((time.monotonic() - attempt.started) * 1000),
                failure_code=error.code,
            )
            attempt.outcome = outcome
            attempt.outcome_recorded = True
            await self._append(
                state,
                "attempt.failed",
                {
                    "attempt_id": attempt.attempt_id,
                    "endpoint": attempt.fact.endpoint.id,
                    "outcome": outcome,
                    "failure_code": error.code,
                    "usage": None,
                },
            )
        if self.health is not None:
            await self.health.record_provider_failure(
                attempt.fact.endpoint.id, error, owner_id=attempt.attempt_id
            )
        attempt.health_recorded = True

    def _usage_dict(self, state: _RequestState) -> dict[str, Any]:
        return {
            "input_tokens": state.input_total,
            "output_tokens": state.output_total,
            "estimated_reserved_usd": _money(state.reserved_total),
            "settled_usd": _money(state.settled_total),
        }

    async def _complete(
        self,
        state: _RequestState,
        status: str,
        *,
        output: str | None = None,
        failure_code: str | None = None,
    ) -> None:
        if state.finalized:
            return
        state.status = status
        state.decision["usage"] = self._usage_dict(state)
        state.decision["finish_reason"] = state.finish_reason
        state.decision["terminal_code"] = state.terminal_code
        debug_body = (
            redact_text(output)
            if output is not None and state.auth.logging_enabled
            else None
        )
        replay_body = (
            output if output is not None and state.idempotency_key is not None else None
        )
        body_expires_at = (
            utcnow() + timedelta(seconds=self.settings.body_log_ttl_seconds)
            if debug_body is not None or replay_body is not None
            else None
        )
        await self.store.update_request(
            request_id=state.request_id,
            tenant_id=state.auth.tenant_id,
            status=status,
            selected_endpoint_id=state.selected.endpoint.id if state.selected else None,
            failure_code=failure_code,
            completed_at=utcnow(),
            decision_document=state.decision,
            response_body=debug_body,
            response_body_expires_at=body_expires_at if debug_body is not None else None,
            replay_body=replay_body,
            replay_body_expires_at=body_expires_at if replay_body is not None else None,
        )
        await self._append(
            state,
            f"request.{status}",
            {
                "status": status,
                "failure_code": failure_code,
                "usage": state.decision["usage"],
                "finish_reason": state.finish_reason,
                "terminal_code": state.terminal_code,
            },
        )
        state.finalized = True

    async def _ensure_failed(self, state: _RequestState, code: str) -> None:
        if not state.finalized:
            state.terminal_code = code
            if state.current_attempt is not None:
                await self._release_abandoned_probe(state.current_attempt)
            await self._complete(state, "failed", failure_code=code)

    async def _complete_stream_error(
        self, state: _RequestState, *, visible: bool, code: str
    ) -> str:
        state.terminal_code = code
        if state.current_attempt is not None:
            await self._release_abandoned_probe(state.current_attempt)
        if visible:
            await self._complete(
                state,
                "interrupted",
                output="".join(state.output_parts),
                failure_code=code,
            )
            return "interrupted"
        await self._ensure_failed(state, code)
        return "error"

    def _state_response(self, state: _RequestState, output: str | None) -> GenerateResponse:
        route = None
        if state.selected is not None:
            route = RouteView(endpoint=state.selected.endpoint.id, model=state.selected.endpoint.model)
        return GenerateResponse(
            request_id=state.request_id,
            route=route,
            decision=_decision_view(state.decision),
            cache=CacheView(status=state.cache_status, reason=state.cache_reason),
            output=output,
            usage=_usage_view(state.decision.get("usage")) or UsageView(**self._usage_dict(state)),
            correlation_id=state.correlation_id,
            status=state.status,
        )

    async def _dispatch_nonstream(self, state: _RequestState) -> ProviderResult:
        while True:
            state.current_attempt = None
            attempt = await self._begin_attempt(state)
            if attempt is not None:
                state.current_attempt = attempt
            if attempt is None:
                if self._retry_allowed(state, retryable=True) and await self._retry_route(
                    state, "endpoint_unavailable"
                ):
                    continue
                raise APIError(
                    503,
                    "no_eligible_endpoint_available",
                    "no eligible endpoint is currently available",
                )
            try:
                result = await self.provider.generate(
                    attempt.fact.endpoint,
                    state.payload,
                    self._remaining_ms(state),
                )
            except ProviderFailure as error:
                await self._failed_attempt(
                    state, attempt, error, visible=False, ttft_ms=None
                )
                if _provider_can_retry(error) and self._retry_allowed(state, retryable=True):
                    if await self._retry_route(state, error.code):
                        continue
                raise APIError(
                    503,
                    "provider_unavailable",
                    "provider request failed",
                    reasons=[{"endpoint": attempt.fact.endpoint.id, "reason": error.code}],
                ) from error
            state.output_parts = [result.text]
            state.finish_reason = result.finish_reason
            ttft = int((time.monotonic() - attempt.started) * 1000)
            await self._finish_attempt(
                state,
                attempt,
                outcome="succeeded" if result.usage is not None else "completed_usage_unknown",
                usage=result.usage,
                ttft_ms=ttft,
                provider_request_id=result.provider_request_id,
            )
            if self.health is not None:
                await self.health.record_success(
                    attempt.fact.endpoint.id, ttft, owner_id=attempt.attempt_id
                )
            attempt.health_recorded = True
            await self._complete(state, "succeeded", output=result.text)
            if (
                state.fingerprint is not None
                and state.cache_status == "miss"
                and result.usage is not None
            ):
                entry = CacheEntry(
                    tenant_id=state.auth.tenant_id,
                    endpoint_id=attempt.fact.endpoint.id,
                    request_hash=state.fingerprint,
                    output=result.text,
                    usage=result.usage,
                    data_version=state.policy.document.cache.data_version,
                    finish_reason=result.finish_reason,
                )
                await self._write_cache(state, entry)
            return result

    async def generate(
        self,
        *,
        auth: AuthContext,
        payload: GenerateRequest,
        idempotency_key: str | None,
        correlation_id: str,
        trace_id: str,
        admission_started: float | None = None,
    ) -> GenerateResponse:
        state: _RequestState | None = None
        try:
            row, state = await self._create_state(
                auth=auth,
                payload=payload,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                trace_id=trace_id,
                admission_started=admission_started,
            )
            if row is not None:
                return self._record_response(row, replay=True)
            assert state is not None
            await self._prepare(state)
            cached = await self._route(state)
            if cached is not None:
                state.output_parts = [cached.output]
                state.input_total = cached.usage.input_tokens
                state.output_total = cached.usage.output_tokens
                state.reserved_total = _ZERO
                state.settled_total = _ZERO
                state.finish_reason = cached.finish_reason
                await self._complete(state, "succeeded", output=cached.output)
                return self._state_response(state, cached.output)
            result = await self._dispatch_nonstream(state)
            return self._state_response(state, result.text)
        except asyncio.CancelledError:
            if state is None:
                await self._cleanup_unadmitted_cancellation(
                    auth=auth, correlation_id=correlation_id
                )
            else:
                await self._cleanup_cancellation(state, visible=False)
            raise
        except APIError as exc:
            if state is not None:
                await self._ensure_failed(state, exc.code)
            raise
        except BudgetExceeded as exc:
            if state is None:
                raise
            await self._ensure_failed(state, "budget_exceeded")
            raise APIError(429, "budget_exceeded", "tenant budget exceeded") from exc
        except BudgetStoreUnavailable as exc:
            if state is None:
                raise
            await self._ensure_failed(state, "budget_store_unavailable")
            raise APIError(503, "budget_store_unavailable", "budget store is unavailable") from exc
        except ProviderFailure as exc:
            if state is None:
                raise
            await self._ensure_failed(state, "provider_unavailable")
            raise APIError(503, "provider_unavailable", "provider request failed") from exc
        except Exception as exc:
            if state is None:
                raise
            await self._ensure_failed(state, "provider_unavailable")
            raise APIError(503, "provider_unavailable", "provider request failed") from exc

    def _sse(self, state: _RequestState, name: str, data: Mapping[str, Any]) -> str:
        event = StreamEvent(name=name, data=_json_safe(data), sequence=state.sse_sequence)
        state.sse_sequence += 1
        return event.encode()

    def _stream_decision(self, state: _RequestState, attempt: int | None = None) -> str:
        route = None
        if state.selected is not None:
            route = {"endpoint": state.selected.endpoint.id, "model": state.selected.endpoint.model}
        data: dict[str, Any] = {
            "request_id": state.request_id,
            "route": route,
            "cache": {"status": state.cache_status, "reason": state.cache_reason},
            "policy": state.policy.name,
            "policy_revision": state.policy.revision,
            "correlation_id": state.correlation_id,
        }
        if attempt is not None:
            data["attempt"] = attempt
        return self._sse(state, "decision", data)

    async def prepare_stream(
        self,
        *,
        auth: AuthContext,
        payload: GenerateRequest,
        idempotency_key: str | None,
        correlation_id: str,
        trace_id: str,
        admission_started: float | None = None,
    ) -> tuple[Request | None, _RequestState | None]:
        """Create or reload one request without routing or reserving budget."""

        try:
            return await self._create_state(
                auth=auth,
                payload=payload,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                trace_id=trace_id,
                admission_started=admission_started,
            )
        except asyncio.CancelledError:
            await self._cleanup_unadmitted_cancellation(
                auth=auth, correlation_id=correlation_id
            )
            raise

    async def stream_generate(
        self,
        *,
        auth: AuthContext,
        payload: GenerateRequest,
        idempotency_key: str | None,
        correlation_id: str,
        trace_id: str,
        admission_started: float | None = None,
    ) -> AsyncIterator[str]:
        """Compatibility wrapper for direct service callers."""

        try:
            row, state = await self.prepare_stream(
                auth=auth,
                payload=payload,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                trace_id=trace_id,
                admission_started=admission_started,
            )
        except GeneratorExit:
            await self._cleanup_unadmitted_cancellation(
                auth=auth, correlation_id=correlation_id
            )
            raise
        events = self.stream_prepared(row, state)
        try:
            async for event in events:
                yield event
        finally:
            with anyio.CancelScope(shield=True):
                await events.aclose()

    async def stream_prepared(
        self, row: Request | None, state: _RequestState | None
    ) -> AsyncIterator[str]:
        """Route and execute an admitted request under the ASGI disconnect listener."""

        if row is not None:
            async for event in self._replay_stream(row):
                yield event
            return
        assert state is not None
        visible = False
        try:
            await self._prepare(state)
            cached = await self._route(state)
            if cached is not None:
                state.output_parts = [cached.output]
                state.input_total = cached.usage.input_tokens
                state.output_total = cached.usage.output_tokens
                state.reserved_total = _ZERO
                state.settled_total = _ZERO
                state.finish_reason = cached.finish_reason
                yield self._stream_decision(state)
                if cached.output:
                    visible = True
                    yield self._sse(state, "token", {"text": cached.output})
                await self._complete(state, "succeeded", output=cached.output)
                yield self._sse(
                    state,
                    "done",
                    {"usage": state.decision["usage"], "finish_reason": cached.finish_reason},
                )
                return

            while True:
                state.current_attempt = None
                attempt = await self._begin_attempt(state)
                if attempt is not None:
                    state.current_attempt = attempt
                if attempt is None:
                    if self._retry_allowed(state, retryable=True) and await self._retry_route(
                        state, "endpoint_unavailable"
                    ):
                        continue
                    raise APIError(
                        503,
                        "no_eligible_endpoint_available",
                        "no eligible endpoint is currently available",
                    )
                yield self._stream_decision(state, attempt.ordinal)
                usage: Usage | None = None
                finish_reason: str | None = None
                ttft_ms: int | None = None
                provider_stream = self.provider.stream(
                    attempt.fact.endpoint,
                    state.payload,
                    self._remaining_ms(state),
                )
                try:
                    try:
                        async for chunk in provider_stream:
                            if chunk.text:
                                if not visible:
                                    ttft_ms = int((time.monotonic() - attempt.started) * 1000)
                                visible = True
                                state.output_parts.append(chunk.text)
                                yield self._sse(state, "token", {"text": chunk.text})
                            if chunk.usage is not None:
                                usage = chunk.usage
                            if chunk.finish_reason is not None:
                                finish_reason = chunk.finish_reason
                                state.finish_reason = finish_reason
                                break
                    finally:
                        await self._close_provider_stream(provider_stream)
                    if finish_reason is None:
                        raise ProviderFailure(
                            "provider_disconnected",
                            "provider stream ended without a terminal event",
                            retryable=not visible,
                            usage=usage,
                        )
                    await self._finish_attempt(
                        state,
                        attempt,
                        outcome="succeeded" if usage is not None else "completed_usage_unknown",
                        usage=usage,
                        ttft_ms=ttft_ms,
                    )
                    if self.health is not None:
                        await self.health.record_success(
                            attempt.fact.endpoint.id,
                            ttft_ms,
                            owner_id=attempt.attempt_id,
                        )
                    attempt.health_recorded = True
                    output = "".join(state.output_parts)
                    await self._complete(state, "succeeded", output=output)
                    if (
                        state.fingerprint is not None
                        and state.cache_status == "miss"
                        and usage is not None
                    ):
                        await self._write_cache(
                            state,
                            CacheEntry(
                                tenant_id=state.auth.tenant_id,
                                endpoint_id=attempt.fact.endpoint.id,
                                request_hash=state.fingerprint,
                                output=output,
                                usage=usage,
                                data_version=state.policy.document.cache.data_version,
                                finish_reason=finish_reason,
                            ),
                        )
                    yield self._sse(
                        state,
                        "done",
                        {"usage": state.decision["usage"], "finish_reason": finish_reason},
                    )
                    return
                except ProviderFailure as error:
                    await self._failed_attempt(
                        state, attempt, error, visible=visible, ttft_ms=ttft_ms
                    )
                    if (
                        not visible
                        and _provider_can_retry(error)
                        and self._retry_allowed(state, retryable=True)
                        and await self._retry_route(state, error.code)
                    ):
                        continue
                    output = "".join(state.output_parts)
                    if visible:
                        state.terminal_code = error.code
                        await self._complete(
                            state, "interrupted", output=output, failure_code=error.code
                        )
                        yield self._sse(
                            state,
                            "interrupted",
                            {
                                "error": {"code": error.code, "message": "provider stream interrupted"},
                                "usage": state.decision["usage"],
                                "correlation_id": state.correlation_id,
                            },
                        )
                    else:
                        state.terminal_code = error.code
                        await self._complete(state, "failed", failure_code=error.code)
                        yield self._sse(
                            state,
                            "error",
                            {
                                "error": {"code": error.code, "message": "provider request failed"},
                                "usage": state.decision["usage"],
                                "correlation_id": state.correlation_id,
                            },
                        )
                    return
        except GeneratorExit:
            await self._cleanup_cancellation(state, visible=visible)
            raise
        except asyncio.CancelledError:
            await self._cleanup_cancellation(state, visible=visible)
            raise
        except APIError as exc:
            if state is None:
                raise
            terminal = await self._complete_stream_error(
                state, visible=visible, code=exc.code
            )
            yield self._sse(
                state,
                terminal,
                {
                    "error": {"code": exc.code, "message": exc.message},
                    "usage": state.decision.get("usage", self._usage_dict(state)),
                    "correlation_id": state.correlation_id,
                },
            )
        except BudgetExceeded:
            if state is None:
                raise
            terminal = await self._complete_stream_error(
                state, visible=visible, code="budget_exceeded"
            )
            yield self._sse(
                state,
                terminal,
                {
                    "error": {"code": "budget_exceeded", "message": "tenant budget exceeded"},
                    "usage": state.decision.get("usage", self._usage_dict(state)),
                    "correlation_id": state.correlation_id,
                },
            )
        except BudgetStoreUnavailable:
            if state is None:
                raise
            terminal = await self._complete_stream_error(
                state, visible=visible, code="budget_store_unavailable"
            )
            yield self._sse(
                state,
                terminal,
                {
                    "error": {"code": "budget_store_unavailable", "message": "budget store is unavailable"},
                    "usage": state.decision.get("usage", self._usage_dict(state)),
                    "correlation_id": state.correlation_id,
                },
            )
        except Exception:
            if state is None:
                raise
            terminal = await self._complete_stream_error(
                state, visible=visible, code="provider_unavailable"
            )
            yield self._sse(
                state,
                terminal,
                {
                    "error": {"code": "provider_unavailable", "message": "provider request failed"},
                    "usage": state.decision.get("usage", self._usage_dict(state)),
                    "correlation_id": state.correlation_id,
                },
            )

    async def _replay_stream(self, row: Request) -> AsyncIterator[str]:
        response = self._record_response(row, replay=True)
        document = dict(row.decision_document or {})
        finish_reason = str(document.get("finish_reason") or "stop")
        usage = response.usage.model_dump() if response.usage else None
        decision = {
            "request_id": response.request_id,
            "route": response.route.model_dump() if response.route else None,
            "cache": response.cache.model_dump(),
            "policy": response.decision.policy,
            "policy_revision": response.decision.policy_revision,
            "correlation_id": response.correlation_id,
            "sequence": 0,
            "idempotent_replay": True,
        }
        yield StreamEvent("decision", decision, 0).encode()
        sequence = 1
        if response.output:
            yield StreamEvent("token", {"text": response.output, "sequence": sequence}, sequence).encode()
            sequence += 1
        if response.status == "succeeded":
            yield StreamEvent(
                "done",
                {"usage": usage, "finish_reason": finish_reason, "sequence": sequence},
                sequence,
            ).encode()
        elif response.status == "interrupted":
            terminal_code = str(
                document.get("terminal_code") or row.failure_code or "provider_disconnected"
            )
            yield StreamEvent(
                "interrupted",
                {
                    "error": {"code": terminal_code, "message": "provider stream interrupted"},
                    "usage": usage,
                    "correlation_id": response.correlation_id,
                    "sequence": sequence,
                },
                sequence,
            ).encode()
        else:
            terminal_code = str(
                document.get("terminal_code") or row.failure_code or "provider_unavailable"
            )
            yield StreamEvent(
                "error",
                {
                    "error": {"code": terminal_code, "message": "original request failed"},
                    "usage": usage,
                    "correlation_id": response.correlation_id,
                    "sequence": sequence,
                },
                sequence,
            ).encode()

    def _stored_body(self, row: Request, *, replay: bool = False) -> str | None:
        if replay:
            if expired(row.replay_body_expires_at, utcnow()):
                return None
            return row.replay_body
        if expired(row.response_body_expires_at, utcnow()):
            return None
        return row.response_body

    def _record_response(self, row: Request, *, replay: bool = False) -> GenerateResponse:
        document = dict(row.decision_document or {})
        route_data = document.get("route")
        if not route_data and row.selected_endpoint is not None:
            route_data = {"endpoint": row.selected_endpoint.id, "model": row.selected_endpoint.model}
        route = RouteView(**route_data) if route_data else None
        usage = _usage_view(document.get("usage"))
        if usage is None:
            usage = self._usage_from_attempts(row)
        return GenerateResponse(
            request_id=row.id,
            route=route,
            decision=_decision_view(document, row),
            cache=CacheView(status=row.cache_status, reason=row.cache_reason),
            output=self._stored_body(row, replay=replay),
            usage=usage,
            correlation_id=row.correlation_id,
            status=row.status,
        )

    def _usage_from_attempts(self, row: Request) -> UsageView | None:
        if not row.attempts:
            return None
        totals = _usage_totals(row)
        return UsageView(
            input_tokens=totals["input"],
            output_tokens=totals["output"],
            estimated_reserved_usd=_money(totals["reserved"]) if row.attempts else None,
            settled_usd=_money(totals["settled"]),
        )

    def _request_view(self, row: Request, *, include_output: bool = True) -> RequestView:
        response = self._record_response(row, replay=False)
        attempts = [
            AttemptView(
                ordinal=attempt.ordinal,
                endpoint=attempt.endpoint_id,
                outcome=attempt.outcome,
                ttft_ms=attempt.ttft_ms,
                latency_ms=attempt.latency_ms,
                input_tokens=attempt.input_tokens,
                output_tokens=attempt.output_tokens,
                reserved_usd=_money(attempt.reservation.reserved_usd) if attempt.reservation else None,
                settled_usd=_money(attempt.reservation.settled_usd) if attempt.reservation else None,
                reservation_state=attempt.reservation.state if attempt.reservation else None,
                price_version=attempt.reservation.price_version if attempt.reservation else None,
            )
            for attempt in row.attempts
        ]
        return RequestView(
            request_id=row.id,
            tenant_id=row.tenant_id,
            policy=row.policy_name,
            policy_revision=row.policy_revision,
            task_type=row.task_type,
            data_class=DataClass(row.data_class),
            status=row.status,
            route=response.route,
            decision=response.decision,
            cache=response.cache,
            attempts=attempts,
            usage=response.usage,
            output=self._stored_body(row) if include_output else None,
            correlation_id=row.correlation_id,
            trace_id=row.trace_id or row.correlation_id,
            created_at=row.created_at,
        )

    async def inspect_request(
        self,
        *,
        auth: AuthContext,
        request_id: str,
        operator_reason: str | None = None,
    ) -> RequestView:
        await self.store.purge_expired_bodies(utcnow())
        if operator_reason is not None:
            auth.require("admin")
            row = await self.store.get_request_for_operator(request_id)
            if row is None:
                raise APIError(404, "not_found", "request not found")
            expires = datetime.now(timezone.utc).timestamp() + self.settings.operator_elevation_ttl_seconds
            await self.store.record_audit_event(
                actor_id=auth.key_id,
                action="operator.elevate",
                resource_type="request",
                resource_id=request_id,
                tenant_id=row.tenant_id,
                payload={
                    "reason": operator_reason,
                    "ttl_seconds": self.settings.operator_elevation_ttl_seconds,
                    "expires_at": expires,
                    "single_request": True,
                },
            )
        else:
            # Owner lookup is tenant-scoped; another tenant receives 404, not
            # 403, and admin scope alone does not bypass the elevation check.
            row = await self.store.get_request(request_id, tenant_id=auth.tenant_id)
            if row is None or "generate" not in auth.scopes:
                raise APIError(404, "not_found", "request not found")
        return self._request_view(row, include_output=operator_reason is None)

    async def list_policies(self, *, auth: AuthContext) -> PolicyListResponse:
        auth.require("admin")
        rows = await self.store.list_policies()
        return PolicyListResponse(
            policies=[
                PolicyView(
                    name=row.name,
                    revision=row.revision,
                    document=PolicyDocument.model_validate(row.document),
                    cohort_percent=row.cohort_percent,
                    is_current=row.is_current,
                    deployment_version=row.deployment_version,
                    created_by=row.created_by,
                    created_at=row.created_at,
                )
                for row in rows
            ]
        )

    async def put_policy(
        self, *, auth: AuthContext, name: str, payload: PolicyWriteRequest
    ) -> PolicyWriteResponse:
        auth.require("admin")
        # Document-only edits do not consume the deployment optimistic lock.
        # Creating the first revision still initializes deployment state.
        changes_deployment = (
            payload.base_revision == 0
            or payload.cohort_percent is not None
            or payload.activate_revision is not None
        )
        try:
            row = await self.store.publish_policy(
                name=name,
                document=payload.document,
                base_revision=payload.base_revision,
                base_deployment_version=(
                    payload.base_deployment_version if changes_deployment else None
                ),
                cohort_percent=payload.cohort_percent,
                activate_revision=payload.activate_revision,
                actor_id=auth.key_id,
            )
        except RevisionConflict as exc:
            raise APIError(409, "revision_conflict", str(exc)) from exc
        except PolicyNotFound as exc:
            raise APIError(404, "not_found", str(exc)) from exc
        except ValueError as exc:
            raise APIError(400, "invalid_request", str(exc)) from exc
        return PolicyWriteResponse(
            name=name,
            revision=row.revision,
            cohort_percent=row.cohort_percent,
            is_current=row.is_current,
            deployment_version=row.deployment_version,
        )

    async def rollback_policy(
        self, *, auth: AuthContext, name: str, payload: RollbackRequest
    ) -> PolicyWriteResponse:
        auth.require("admin")
        try:
            row = await self.store.rollback_policy(
                name=name,
                activate_revision=payload.activate_revision,
                base_revision=payload.base_revision,
                base_deployment_version=payload.base_deployment_version,
                actor_id=auth.key_id,
            )
        except RevisionConflict as exc:
            raise APIError(409, "revision_conflict", str(exc)) from exc
        except PolicyNotFound as exc:
            raise APIError(404, "not_found", str(exc)) from exc
        except ValueError as exc:
            raise APIError(400, "invalid_request", str(exc)) from exc
        return PolicyWriteResponse(
            name=name,
            revision=row.revision,
            cohort_percent=row.cohort_percent,
            is_current=row.is_current,
            deployment_version=row.deployment_version,
        )

    async def aggregates(
        self, *, auth: AuthContext, period: str, tenant_id: str | None = None
    ) -> AggregateListResponse:
        if "admin" in auth.scopes:
            target_tenant = tenant_id
        else:
            auth.require("generate")
            if tenant_id is not None and tenant_id != auth.tenant_id:
                raise APIError(404, "not_found", "tenant not found")
            target_tenant = auth.tenant_id
        if period not in {"monthly", "all"}:
            raise APIError(400, "invalid_request", "period must be monthly or all")
        now = datetime.now(timezone.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        async with self.sessions() as session:
            query = select(Request).options(
                selectinload(Request.attempts).selectinload(Attempt.reservation)
            )
            if target_tenant is not None:
                query = query.where(Request.tenant_id == target_tenant)
            if period == "monthly":
                query = query.where(Request.created_at >= start)
            rows = list((await session.scalars(query)).all())
        grouped: dict[str, list[Request]] = {}
        for row in rows:
            grouped.setdefault(row.tenant_id, []).append(row)
        result = [self._aggregate(tenant, period, items) for tenant, items in sorted(grouped.items())]
        return AggregateListResponse(aggregates=result)

    def _aggregate(self, tenant_id: str, period: str, rows: Sequence[Request]) -> AggregateView:
        attempts = [attempt for row in rows for attempt in row.attempts]
        reservations = [attempt.reservation for attempt in attempts if attempt.reservation is not None]
        ttfts = [attempt.ttft_ms for attempt in attempts if attempt.ttft_ms is not None]
        latencies = [attempt.latency_ms for attempt in attempts if attempt.latency_ms is not None]
        settled = sum(
            (item.settled_usd for item in reservations if item.state == "settled"), _ZERO
        )
        held = sum((item.reserved_usd for item in reservations if item.state == "held"), _ZERO)
        return AggregateView(
            tenant_id=tenant_id,
            period=period,
            requests=len(rows),
            errors=sum(1 for row in rows if row.failure_code is not None),
            cache_hits=sum(1 for row in rows if row.cache_status == "hit"),
            cache_misses=sum(1 for row in rows if row.cache_status == "miss"),
            cache_bypassed=sum(1 for row in rows if row.cache_status == "bypassed"),
            cache_not_attempted=sum(1 for row in rows if row.cache_status == "not_attempted"),
            spend_usd=_money(settled) or "0",
            held_usd=_money(held) or "0",
            ttft_avg_ms=sum(ttfts) / len(ttfts) if ttfts else None,
            p50_ttft_ms=_percentile(ttfts, 0.50),
            p95_ttft_ms=_percentile(ttfts, 0.95),
            latency_avg_ms=sum(latencies) / len(latencies) if latencies else None,
            p50_latency_ms=_percentile(latencies, 0.50),
            p95_latency_ms=_percentile(latencies, 0.95),
        )


def _percentile(values: Sequence[int], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return float(ordered[max(0, ceil(quantile * len(ordered)) - 1)])


__all__ = ["DatabaseAuthenticator", "GatewayService"]
