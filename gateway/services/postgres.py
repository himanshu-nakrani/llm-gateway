"""Postgres repository for policies, endpoint facts, and decision records.

Typical generate call ordering:

1. Hash the presented gateway key outside this repository and call
   :meth:`PostgresStore.get_gateway_key_by_hash`; resolve tenant from that row.
2. Call :meth:`PostgresStore.resolve_policy` once and pin the returned revision.
3. Resolve endpoint facts and perform eligibility/ranking before any cache read.
4. Call :meth:`PostgresStore.get_or_create_request` with a canonical body hash.
5. For each dispatch, call :meth:`PostgresStore.record_attempt` (pending), then
   ``PostgresLedger.reserve``, then dispatch.  Record exclusions and outbox events
   as decisions are made.  Settle/void through the ledger; update the attempt and
   request with their final facts.  With missing usage, do neither settle nor void.

``append_event`` locks the request and allocates the next sequence when its
``sequence`` argument is omitted.  No repository method accepts or returns a
plaintext gateway key.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import joinedload, selectinload

from gateway.contracts import (
    DataClass,
    EndpointFacts,
    EndpointSpec,
    PolicyDocument,
    Price,
    ResolvedPolicy,
)
from gateway.db import SessionFactory, session_factory_for
from gateway.models import (
    Attempt,
    AuditEvent,
    Budget,
    DecisionExclusion,
    Endpoint,
    EventOutbox,
    GatewayKey,
    PriceTable,
    QualityFloor,
    Request,
    RoutePolicy,
    new_id,
    utcnow,
)

_UNSET = object()


class IdempotencyConflict(ValueError):
    """The same tenant/idempotency key was used for a different request body."""


class RevisionConflict(ValueError):
    """An editor attempted to publish from a stale policy revision."""


class PolicyNotFound(LookupError):
    """A policy or requested activation revision does not exist."""


def policy_cohort_bucket(request_id: str) -> int:
    """Return a stable 0..99 bucket derived only from the request ID."""

    digest = hashlib.sha256(request_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % 100


def _resolved_policy(row: RoutePolicy) -> ResolvedPolicy:
    return ResolvedPolicy(
        name=row.name,
        revision=row.revision,
        document=PolicyDocument.model_validate(row.document),
        cohort_percent=row.cohort_percent,
        is_current=row.is_current,
    )


def _deployment_versions(
    rows: Collection[RoutePolicy],
    base_deployment_version: int | None,
    *,
    changes_deployment: bool,
) -> tuple[int, int]:
    current = max((row.deployment_version for row in rows), default=0)
    if base_deployment_version is None:
        if changes_deployment:
            raise ValueError(
                "base_deployment_version is required for deployment changes"
            )
        return current, current
    if base_deployment_version != current:
        raise RevisionConflict(
            f"base_deployment_version {base_deployment_version} is stale; "
            f"current is {current}"
        )
    return current, current + 1 if changes_deployment else current


def _request_load_options() -> tuple[Any, ...]:
    return (
        selectinload(Request.attempts).selectinload(Attempt.reservation),
        selectinload(Request.exclusions),
        selectinload(Request.events),
        joinedload(Request.selected_endpoint),
    )


class PostgresStore:
    def __init__(self, bind: AsyncEngine | SessionFactory) -> None:
        self._sessions = session_factory_for(bind)

    async def resolve_policy(self, name: str, request_id: str) -> ResolvedPolicy | None:
        """Pin a revision using the current default and newer cohort revisions.

        The current row is the fallback.  Among newer, non-current rows, the
        highest revision whose ``cohort_percent`` exceeds the request-ID bucket
        wins.  Activating a revision should therefore clear older cohort flags.
        """

        async with self._sessions() as session:
            rows = list(
                (
                    await session.scalars(
                        select(RoutePolicy)
                        .where(RoutePolicy.name == name)
                        .order_by(RoutePolicy.revision.desc())
                    )
                ).all()
            )
        if not rows:
            return None
        current = next((row for row in rows if row.is_current), None)
        if current is None:
            return None
        bucket = policy_cohort_bucket(request_id)
        selected = next(
            (
                row
                for row in rows
                if not row.is_current
                and row.revision > current.revision
                and row.cohort_percent > bucket
            ),
            current,
        )
        return _resolved_policy(selected)

    async def get_policy_revision(self, name: str, revision: int) -> ResolvedPolicy | None:
        """Look up an immutable revision without applying cohort selection."""

        async with self._sessions() as session:
            row = await session.get(RoutePolicy, (name, revision))
            return _resolved_policy(row) if row is not None else None

    async def get_endpoint_facts(
        self, endpoint_ids: Collection[str] | None = None, *, at: datetime | None = None
    ) -> dict[str, EndpointFacts]:
        """Return capabilities, the effective price, and latest scores per task."""

        effective_at = at or utcnow()
        async with self._sessions() as session:
            endpoint_query = select(Endpoint).order_by(Endpoint.id)
            price_query = select(PriceTable).where(PriceTable.effective_from <= effective_at)
            quality_query = select(QualityFloor)
            if endpoint_ids is not None:
                ids = tuple(endpoint_ids)
                if not ids:
                    return {}
                endpoint_query = endpoint_query.where(Endpoint.id.in_(ids))
                price_query = price_query.where(PriceTable.endpoint_id.in_(ids))
                quality_query = quality_query.where(QualityFloor.endpoint_id.in_(ids))
            endpoints = list((await session.scalars(endpoint_query)).all())
            prices = list(
                (
                    await session.scalars(
                        price_query.order_by(
                            PriceTable.endpoint_id,
                            PriceTable.effective_from.desc(),
                            PriceTable.version.desc(),
                        )
                    )
                ).all()
            )
            qualities = list(
                (
                    await session.scalars(
                        quality_query.order_by(
                            QualityFloor.endpoint_id,
                            QualityFloor.task_type,
                            QualityFloor.created_at.desc(),
                            QualityFloor.eval_run_id.desc(),
                        )
                    )
                ).all()
            )

        current_prices: dict[str, PriceTable] = {}
        for row in prices:
            current_prices.setdefault(row.endpoint_id, row)
        current_scores: dict[tuple[str, str], QualityFloor] = {}
        for row in qualities:
            current_scores.setdefault((row.endpoint_id, row.task_type), row)

        facts: dict[str, EndpointFacts] = {}
        for row in endpoints:
            price_row = current_prices.get(row.id)
            price = None
            if price_row is not None:
                price = Price(
                    endpoint_id=price_row.endpoint_id,
                    version=price_row.version,
                    input_per_mtok=price_row.input_per_mtok,
                    output_per_mtok=price_row.output_per_mtok,
                )
            scores = {
                task_type: float(score.score)
                for (endpoint_id, task_type), score in current_scores.items()
                if endpoint_id == row.id
            }
            facts[row.id] = EndpointFacts(
                endpoint=EndpointSpec(
                    id=row.id,
                    provider=row.provider,
                    model=row.model,
                    regions=tuple(row.regions),
                    data_classes=tuple(DataClass(value) for value in row.data_classes),
                    max_context=row.max_context,
                    supports_tools=row.supports_tools,
                    supports_schema=row.supports_schema,
                    enabled=row.enabled,
                ),
                price=price,
                quality_scores=scores,
            )
        return facts

    async def get_gateway_key_by_hash(
        self, key_hash: str, *, required_scope: str | None = None
    ) -> GatewayKey | None:
        """Find an active hashed key; plaintext is neither accepted nor returned."""

        async with self._sessions() as session:
            row = await session.scalar(
                select(GatewayKey)
                .where(GatewayKey.key_hash == key_hash, GatewayKey.status == "active")
                .options(joinedload(GatewayKey.tenant))
            )
            if row is None:
                return None
            if row.expires_at is not None and row.expires_at <= utcnow():
                return None
            if required_scope is not None and required_scope not in row.scopes:
                return None
            if row.tenant.status != "active":
                return None
            return row

    async def list_policies(self) -> list[RoutePolicy]:
        """Return every immutable revision for the admin revision/diff view."""

        async with self._sessions() as session:
            rows = await session.scalars(
                select(RoutePolicy).order_by(RoutePolicy.name, RoutePolicy.revision.desc())
            )
            return list(rows.all())

    async def publish_policy(
        self,
        *,
        name: str,
        document: PolicyDocument,
        base_revision: int,
        base_deployment_version: int | None,
        cohort_percent: int | None,
        activate_revision: int | None,
        actor_id: str,
    ) -> RoutePolicy:
        """Create a revision or explicitly deploy an existing immutable one.

        With no activation target, saving creates a draft; a cohort percentage
        publishes that new revision beside the current one and 100% activates
        it.  With activate_revision, the document must match that existing
        revision and only its deployment state changes.  The latest-revision
        check is the optimistic lock in both forms.
        """

        if cohort_percent is not None and not 0 <= cohort_percent <= 100:
            raise ValueError("cohort_percent must be between 0 and 100")

        async with self._sessions.begin() as session:
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtext(name)))
            )
            rows = list(
                (
                    await session.scalars(
                        select(RoutePolicy)
                        .where(RoutePolicy.name == name)
                        .order_by(RoutePolicy.revision.desc())
                    )
                ).all()
            )
            latest = rows[0].revision if rows else 0
            if latest != base_revision:
                raise RevisionConflict(
                    f"base_revision {base_revision} is stale; latest is {latest}"
                )

            deployment_change = (
                activate_revision is not None or cohort_percent is not None or not rows
            )
            current_deployment_version, next_deployment_version = _deployment_versions(
                rows,
                base_deployment_version,
                changes_deployment=deployment_change,
            )

            if activate_revision is not None:
                # Activation is a deployment operation on an existing immutable
                # revision, not a request to rewrite its document.  This is the
                # shape used by the console's explicit cohort Publish action.
                target = await session.get(RoutePolicy, (name, activate_revision))
                if target is None:
                    raise PolicyNotFound(f"policy revision {activate_revision} was not found")
                if document.model_dump(mode="json") != target.document:
                    raise ValueError(
                        "document does not match activate_revision; save a new revision first"
                    )
                if cohort_percent is not None and cohort_percent < 100:
                    if target.is_current:
                        raise ValueError(
                            "save a new revision before publishing a current revision to a cohort"
                        )
                    current = next((row for row in rows if row.is_current), None)
                    if current is not None and target.revision <= current.revision:
                        raise ValueError(
                            "cohort revision must be newer than the current revision"
                        )
                    for candidate in rows:
                        if not candidate.is_current:
                            candidate.cohort_percent = 0
                    target.is_current = False
                    target.cohort_percent = cohort_percent
                    active_revision = next(
                        (row.revision for row in rows if row.is_current), None
                    )
                else:
                    for candidate in rows:
                        candidate.is_current = False
                        candidate.cohort_percent = 0
                    await session.flush()
                    target.is_current = True
                    target.cohort_percent = 100
                    active_revision = target.revision
                for candidate in rows:
                    candidate.deployment_version = next_deployment_version
                session.add(
                    AuditEvent(
                        actor_id=actor_id,
                        action="policy.publish",
                        resource_type="policy",
                        resource_id=name,
                        payload={
                            "base_revision": base_revision,
                            "base_deployment_version": base_deployment_version,
                            "deployment_version": next_deployment_version,
                            "revision": target.revision,
                            "cohort_percent": cohort_percent,
                            "activate_revision": activate_revision,
                            "active_revision": active_revision,
                            "deployment_only": True,
                        },
                    )
                )
                await session.flush()
                return target

            revision = latest + 1
            new_row = RoutePolicy(
                name=name,
                revision=revision,
                document=document.model_dump(mode="json"),
                cohort_percent=0,
                is_current=False,
                deployment_version=current_deployment_version,
                created_by=actor_id,
            )
            session.add(new_row)
            await session.flush()

            should_activate = not rows or cohort_percent == 100
            active_revision = revision
            if should_activate:
                target = (
                    new_row
                    if active_revision == revision
                    else await session.get(RoutePolicy, (name, active_revision))
                )
                if target is None:
                    raise PolicyNotFound(f"policy revision {active_revision} was not found")
                # Clear the old current/cohort state before setting the new
                # current row because Postgres enforces one current per name.
                for candidate in (*rows, new_row):
                    candidate.is_current = False
                    candidate.cohort_percent = 0
                await session.flush()
                target.is_current = True
                target.cohort_percent = 100
            else:
                if cohort_percent is not None:
                    new_row.cohort_percent = cohort_percent
                active_revision = next(
                    (row.revision for row in rows if row.is_current), None
                )

            if deployment_change:
                for candidate in (*rows, new_row):
                    candidate.deployment_version = next_deployment_version

            session.add(
                AuditEvent(
                    tenant_id=None,
                    actor_id=actor_id,
                    action="policy.publish",
                    resource_type="policy",
                    resource_id=name,
                    payload={
                        "base_revision": base_revision,
                        "base_deployment_version": base_deployment_version,
                        "deployment_version": new_row.deployment_version,
                        "revision": revision,
                        "cohort_percent": cohort_percent,
                        "activate_revision": activate_revision,
                        "active_revision": active_revision,
                    },
                )
            )
            await session.flush()
            return new_row

    async def rollback_policy(
        self,
        *,
        name: str,
        activate_revision: int,
        base_revision: int | None,
        base_deployment_version: int | None,
        actor_id: str,
    ) -> RoutePolicy:
        """Restore a revision for new requests without rewriting history."""

        async with self._sessions.begin() as session:
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtext(name)))
            )
            rows = list(
                (
                    await session.scalars(
                        select(RoutePolicy)
                        .where(RoutePolicy.name == name)
                        .order_by(RoutePolicy.revision.desc())
                    )
                ).all()
            )
            current = next((row for row in rows if row.is_current), None)
            if base_revision is not None and (
                current is None or current.revision != base_revision
            ):
                raise RevisionConflict("policy current revision changed during editing")
            _current_version, next_deployment_version = _deployment_versions(
                rows,
                base_deployment_version,
                changes_deployment=True,
            )
            target = await session.get(RoutePolicy, (name, activate_revision))
            if target is None:
                raise PolicyNotFound(f"policy revision {activate_revision} was not found")
            for row in rows:
                row.is_current = False
                row.cohort_percent = 0
            await session.flush()
            target.is_current = True
            target.cohort_percent = 100
            for row in rows:
                row.deployment_version = next_deployment_version
            session.add(
                AuditEvent(
                    actor_id=actor_id,
                    action="policy.rollback",
                    resource_type="policy",
                    resource_id=name,
                    payload={
                        "base_revision": base_revision,
                        "base_deployment_version": base_deployment_version,
                        "deployment_version": next_deployment_version,
                        "activate_revision": activate_revision,
                    },
                )
            )
            await session.flush()
            return target

    async def get_budget(self, tenant_id: str, period: str) -> Budget | None:
        async with self._sessions() as session:
            return await session.get(Budget, (tenant_id, period))

    async def get_or_create_request(
        self,
        *,
        request_id: str,
        tenant_id: str,
        policy_name: str,
        policy_revision: int,
        task_type: str,
        data_class: DataClass | str,
        idempotency_key: str | None,
        request_hash: str | None,
        correlation_id: str,
        trace_id: str | None = None,
        decision_document: Mapping[str, Any] | None = None,
        response_body: str | None = None,
        status: str = "pending",
        cache_status: str = "not_attempted",
        cache_reason: str | None = None,
    ) -> tuple[Request, bool]:
        """Return ``(request, created)`` and enforce idempotency atomically.

        A repeated key/hash returns the original row.  The same key with a
        different hash raises :class:`IdempotencyConflict` and writes nothing.
        """

        if idempotency_key is not None and not request_hash:
            raise ValueError("request_hash is required with an idempotency_key")
        data_class_value = data_class.value if isinstance(data_class, DataClass) else data_class
        async with self._sessions.begin() as session:
            if idempotency_key is not None:
                # Collision only adds serialization; the unique index remains the
                # correctness boundary.  This closes the check/insert race.
                await session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            func.hashtext(tenant_id), func.hashtext(idempotency_key)
                        )
                    )
                )
                existing = await session.scalar(
                    select(Request)
                    .where(
                        Request.tenant_id == tenant_id,
                        Request.idempotency_key == idempotency_key,
                    )
                    .options(*_request_load_options())
                )
                if existing is not None:
                    if existing.request_hash != request_hash:
                        raise IdempotencyConflict(
                            "idempotency key was already used for a different request"
                        )
                    return existing, False
            row = Request(
                id=request_id,
                tenant_id=tenant_id,
                policy_name=policy_name,
                policy_revision=policy_revision,
                task_type=task_type,
                data_class=data_class_value,
                status=status,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                correlation_id=correlation_id,
                trace_id=trace_id,
                decision_document=dict(decision_document or {}),
                response_body=response_body,
                cache_status=cache_status,
                cache_reason=cache_reason,
            )
            session.add(row)
            await session.flush()
            return row, True

    async def get_request_by_idempotency(
        self, tenant_id: str, idempotency_key: str
    ) -> Request | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(Request)
                .where(
                    Request.tenant_id == tenant_id,
                    Request.idempotency_key == idempotency_key,
                )
                .options(*_request_load_options())
            )

    async def get_request_by_correlation_id(
        self, correlation_id: str, *, tenant_id: str
    ) -> Request | None:
        """Find one admission by its unique correlation ID within a tenant."""

        async with self._sessions() as session:
            return await session.scalar(
                select(Request)
                .where(
                    Request.correlation_id == correlation_id,
                    Request.tenant_id == tenant_id,
                )
                .options(*_request_load_options())
            )

    async def get_request(self, request_id: str, *, tenant_id: str) -> Request | None:
        """Owner-scoped inspection; another tenant receives the same ``None``."""

        async with self._sessions() as session:
            return await session.scalar(
                select(Request)
                .where(Request.id == request_id, Request.tenant_id == tenant_id)
                .options(*_request_load_options())
            )

    async def get_request_for_operator(self, request_id: str) -> Request | None:
        """Unscoped lookup used only after explicit admin elevation is authorized."""

        async with self._sessions() as session:
            return await session.scalar(
                select(Request)
                .where(Request.id == request_id)
                .options(*_request_load_options())
            )

    async def update_request(
        self,
        *,
        request_id: str,
        tenant_id: str,
        status: str | None = None,
        cache_status: str | None = None,
        cache_reason: str | None | object = _UNSET,
        selected_endpoint_id: str | None | object = _UNSET,
        failure_code: str | None | object = _UNSET,
        completed_at: datetime | None | object = _UNSET,
        decision_document: Mapping[str, Any] | None | object = _UNSET,
        response_body: str | None | object = _UNSET,
        response_body_expires_at: datetime | None | object = _UNSET,
        replay_body: str | None | object = _UNSET,
        replay_body_expires_at: datetime | None | object = _UNSET,
        expected_status: str | None = None,
    ) -> Request | None:
        """Update mutable request state only when the tenant owns the request."""

        async with self._sessions.begin() as session:
            query = select(Request).where(
                Request.id == request_id, Request.tenant_id == tenant_id
            )
            if expected_status is not None:
                query = query.where(Request.status == expected_status)
            row = await session.scalar(query.with_for_update())
            if row is None:
                return None
            if status is not None:
                row.status = status
            if cache_status is not None:
                row.cache_status = cache_status
            if cache_reason is not _UNSET:
                row.cache_reason = cache_reason  # type: ignore[assignment]
            if selected_endpoint_id is not _UNSET:
                row.selected_endpoint_id = selected_endpoint_id  # type: ignore[assignment]
            if failure_code is not _UNSET:
                row.failure_code = failure_code  # type: ignore[assignment]
            if completed_at is not _UNSET:
                row.completed_at = completed_at  # type: ignore[assignment]
            if decision_document is not _UNSET:
                document = dict(decision_document or {})  # type: ignore[arg-type]
                row.decision_document = document
                # The JSON snapshot and its relational projection change in
                # one transaction; historical phases remain in event_outbox.
                await session.execute(
                    delete(DecisionExclusion).where(
                        DecisionExclusion.request_id == request_id
                    )
                )
                for item in document.get("excluded", []):
                    if not isinstance(item, Mapping):
                        continue
                    endpoint_id = str(item.get("endpoint", item.get("endpoint_id", "")))
                    if not endpoint_id:
                        continue
                    session.add(
                        DecisionExclusion(
                            request_id=request_id,
                            endpoint_id=endpoint_id,
                            reason_code=str(item.get("reason", item.get("reason_code", ""))),
                            phase=str(item.get("phase", "eligibility")),
                        )
                    )
            if response_body is not _UNSET:
                row.response_body = response_body  # type: ignore[assignment]
            if response_body_expires_at is not _UNSET:
                row.response_body_expires_at = response_body_expires_at  # type: ignore[assignment]
            if replay_body is not _UNSET:
                row.replay_body = replay_body  # type: ignore[assignment]
            if replay_body_expires_at is not _UNSET:
                row.replay_body_expires_at = replay_body_expires_at  # type: ignore[assignment]
            await session.flush()
            return row

    async def purge_expired_bodies(self, now: datetime) -> int:
        """Remove expired debug and replay bodies before reading them."""

        async with self._sessions.begin() as session:
            debug_result = await session.execute(
                update(Request)
                .where(
                    Request.response_body_expires_at.is_not(None),
                    Request.response_body_expires_at <= now,
                )
                .values(response_body=None, response_body_expires_at=None)
            )
            replay_result = await session.execute(
                update(Request)
                .where(
                    Request.replay_body_expires_at.is_not(None),
                    Request.replay_body_expires_at <= now,
                )
                .values(replay_body=None, replay_body_expires_at=None)
            )
            return int((debug_result.rowcount or 0) + (replay_result.rowcount or 0))

    async def record_attempt(
        self,
        *,
        attempt_id: str,
        request_id: str,
        ordinal: int,
        endpoint_id: str,
        outcome: str | None = None,
        ttft_ms: int | None | object = _UNSET,
        latency_ms: int | None | object = _UNSET,
        input_tokens: int | None | object = _UNSET,
        output_tokens: int | None | object = _UNSET,
        cost_usd: Decimal | None | object = _UNSET,
        provider_request_id: str | None | object = _UNSET,
        failure_code: str | None | object = _UNSET,
    ) -> Attempt:
        """Create or update one stable attempt ID without duplicating its ordinal."""

        if cost_usd is not _UNSET and cost_usd is not None:
            if not isinstance(cost_usd, Decimal) or not cost_usd.is_finite() or cost_usd < 0:
                raise ValueError("cost_usd must be a finite, non-negative Decimal or None")
        values = {
            "ttft_ms": ttft_ms,
            "latency_ms": latency_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "provider_request_id": provider_request_id,
            "failure_code": failure_code,
        }
        async with self._sessions.begin() as session:
            row = await session.scalar(
                select(Attempt).where(Attempt.id == attempt_id).with_for_update()
            )
            if row is None:
                row = Attempt(
                    id=attempt_id,
                    request_id=request_id,
                    ordinal=ordinal,
                    endpoint_id=endpoint_id,
                    outcome=outcome or "pending",
                    **{
                        key: (None if value is _UNSET else value)
                        for key, value in values.items()
                    },
                )
                session.add(row)
            else:
                if (
                    row.request_id != request_id
                    or row.ordinal != ordinal
                    or row.endpoint_id != endpoint_id
                ):
                    raise ValueError("attempt identity fields are immutable")
                if outcome is not None:
                    row.outcome = outcome
                for key, value in values.items():
                    if value is not _UNSET:
                        setattr(row, key, value)
            await session.flush()
            return row

    async def record_exclusion(
        self,
        *,
        request_id: str,
        endpoint_id: str,
        reason_code: str,
        phase: str = "eligibility",
    ) -> DecisionExclusion:
        async with self._sessions.begin() as session:
            row = await session.scalar(
                select(DecisionExclusion)
                .where(
                    DecisionExclusion.request_id == request_id,
                    DecisionExclusion.endpoint_id == endpoint_id,
                )
                .with_for_update()
            )
            if row is not None:
                if row.reason_code != reason_code or row.phase != phase:
                    raise ValueError("a decision exclusion cannot be rewritten")
                return row
            row = DecisionExclusion(
                request_id=request_id,
                endpoint_id=endpoint_id,
                reason_code=reason_code,
                phase=phase,
            )
            session.add(row)
            await session.flush()
            return row

    async def append_event(
        self,
        *,
        request_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        trace_id: str,
        sequence: int | None = None,
        schema_version: int = 1,
        event_id: str | None = None,
    ) -> EventOutbox:
        """Append one event, allocating a gapless next sequence under request lock."""

        async with self._sessions.begin() as session:
            locked_request = await session.scalar(
                select(Request.id).where(Request.id == request_id).with_for_update()
            )
            if locked_request is None:
                raise ValueError("cannot append an event for a missing request")
            previous = await session.scalar(
                select(func.max(EventOutbox.sequence)).where(EventOutbox.request_id == request_id)
            )
            next_sequence = 0 if previous is None else previous + 1
            if sequence is None:
                sequence = next_sequence
            elif sequence != next_sequence:
                raise ValueError(f"expected event sequence {next_sequence}, got {sequence}")
            row = EventOutbox(
                event_id=event_id or new_id(),
                request_id=request_id,
                sequence=sequence,
                schema_version=schema_version,
                event_type=event_type,
                payload=dict(payload),
                trace_id=trace_id,
            )
            session.add(row)
            await session.flush()
            return row

    async def record_audit_event(
        self,
        *,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        tenant_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
        trace_id: str | None = None,
        event_id: str | None = None,
    ) -> AuditEvent:
        async with self._sessions.begin() as session:
            row = AuditEvent(
                event_id=event_id or new_id(),
                tenant_id=tenant_id,
                actor_id=actor_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                payload=dict(payload or {}),
                trace_id=trace_id,
            )
            session.add(row)
            await session.flush()
            return row


__all__ = [
    "IdempotencyConflict",
    "PolicyNotFound",
    "PostgresStore",
    "RevisionConflict",
    "policy_cohort_bucket",
]
