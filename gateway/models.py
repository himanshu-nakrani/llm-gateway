"""SQLAlchemy models for the Postgres system of record.

Money is always stored as ``Numeric`` and exposed as ``Decimal``.  Request and
response bodies are deliberately absent: decision records contain metadata only.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


MONEY_PRECISION = 36
MONEY_SCALE = 18


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


def json_type() -> JSON:
    """Return portable JSON which is JSONB on Postgres."""

    return JSON().with_variant(JSONB(), "postgresql")


def money_type() -> Numeric:
    return Numeric(MONEY_PRECISION, MONEY_SCALE)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
        nullable=False,
    )


class Tenant(TimestampMixin, Base):
    __tablename__ = "tenant"
    __table_args__ = (
        CheckConstraint(
            "default_data_class IN ('public', 'customer', 'regulated')",
            name="valid_default_data_class",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", server_default="active")
    default_data_class: Mapped[str] = mapped_column(
        String(16), default="customer", server_default="customer", nullable=False
    )
    access_scope: Mapped[str] = mapped_column(
        String(128), default="default", server_default="default", nullable=False
    )
    quota_per_minute: Mapped[int] = mapped_column(
        Integer, default=60, server_default="60", nullable=False
    )
    logging_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )

    gateway_keys: Mapped[list[GatewayKey]] = relationship(back_populates="tenant")
    budgets: Mapped[list[Budget]] = relationship(back_populates="tenant")
    requests: Mapped[list[Request]] = relationship(back_populates="tenant")


class GatewayKey(TimestampMixin, Base):
    __tablename__ = "gateway_key"
    __table_args__ = (
        CheckConstraint("length(key_hash) = 64", name="sha256_hex"),
        CheckConstraint("status IN ('active', 'disabled', 'revoked')", name="valid_status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    scopes: Mapped[list[str]] = mapped_column(json_type(), default=list, server_default="[]")
    status: Mapped[str] = mapped_column(String(32), default="active", server_default="active")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    tenant: Mapped[Tenant] = relationship(back_populates="gateway_keys")


class RoutePolicy(TimestampMixin, Base):
    __tablename__ = "route_policy"
    __table_args__ = (
        CheckConstraint("cohort_percent BETWEEN 0 AND 100", name="valid_cohort_percent"),
        Index(
            "uq_route_policy_current_name",
            "name",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Deployment columns may change; name/revision/document/created_by are immutable.
    document: Mapped[dict[str, Any]] = mapped_column(json_type(), nullable=False)
    cohort_percent: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    is_current: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # Shared by every revision of a policy; incremented by deployment writes.
    deployment_version: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)

    requests: Mapped[list[Request]] = relationship(back_populates="policy")


class Endpoint(TimestampMixin, Base):
    __tablename__ = "endpoint"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    provider: Mapped[str] = mapped_column(String(128), nullable=False)
    model: Mapped[str] = mapped_column(String(256), nullable=False)
    regions: Mapped[list[str]] = mapped_column(json_type(), default=list, server_default="[]")
    data_classes: Mapped[list[str]] = mapped_column(json_type(), default=list, server_default="[]")
    max_context: Mapped[int] = mapped_column(Integer, nullable=False)
    supports_tools: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    supports_schema: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    prices: Mapped[list[PriceTable]] = relationship(back_populates="endpoint")
    quality_floors: Mapped[list[QualityFloor]] = relationship(back_populates="endpoint")
    attempts: Mapped[list[Attempt]] = relationship(back_populates="endpoint")


class PriceTable(TimestampMixin, Base):
    __tablename__ = "price_table"
    __table_args__ = (
        CheckConstraint("input_per_mtok >= 0", name="nonnegative_input_price"),
        CheckConstraint("output_per_mtok >= 0", name="nonnegative_output_price"),
    )

    endpoint_id: Mapped[str] = mapped_column(ForeignKey("endpoint.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    input_per_mtok: Mapped[Decimal] = mapped_column(money_type(), nullable=False)
    output_per_mtok: Mapped[Decimal] = mapped_column(money_type(), nullable=False)
    effective_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False
    )

    endpoint: Mapped[Endpoint] = relationship(back_populates="prices")


class Budget(TimestampMixin, Base):
    __tablename__ = "budget"
    __table_args__ = (
        CheckConstraint("limit_usd >= 0", name="nonnegative_limit"),
        CheckConstraint("available_usd >= 0", name="nonnegative_available"),
        CheckConstraint("available_usd <= limit_usd", name="available_within_limit"),
    )

    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), primary_key=True)
    period: Mapped[str] = mapped_column(String(64), primary_key=True)
    limit_usd: Mapped[Decimal] = mapped_column(money_type(), nullable=False)
    available_usd: Mapped[Decimal] = mapped_column(money_type(), nullable=False)

    tenant: Mapped[Tenant] = relationship(back_populates="budgets")
    reservations: Mapped[list[Reservation]] = relationship(back_populates="budget")


class Request(TimestampMixin, Base):
    __tablename__ = "request"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="tenant_idempotency_key"),
        ForeignKeyConstraint(
            ["policy_name", "policy_revision"],
            ["route_policy.name", "route_policy.revision"],
        ),
        CheckConstraint(
            "data_class IN ('public', 'customer', 'regulated')", name="valid_data_class"
        ),
        Index("ix_request_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), nullable=False)
    policy_name: Mapped[str] = mapped_column(String(128), nullable=False)
    policy_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    task_type: Mapped[str] = mapped_column(String(64), nullable=False)
    data_class: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", server_default="pending")
    idempotency_key: Mapped[str | None] = mapped_column(String(256))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    cache_status: Mapped[str] = mapped_column(
        String(32), default="not_attempted", server_default="not_attempted"
    )
    cache_reason: Mapped[str | None] = mapped_column(String(128))
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    trace_id: Mapped[str | None] = mapped_column(String(64))
    # The stored decision is the inspector's source of truth; it is never
    # recomputed from current policy or endpoint state.
    decision_document: Mapped[dict[str, Any]] = mapped_column(
        json_type(), default=dict, server_default="{}", nullable=False
    )
    # Debug inspection bodies are redacted and exist only with tenant opt-in.
    response_body: Mapped[str | None] = mapped_column(Text)
    response_body_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Exact replay bodies are restricted to the idempotency path and are never
    # used as the default inspector response.
    replay_body: Mapped[str | None] = mapped_column(Text)
    replay_body_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    selected_endpoint_id: Mapped[str | None] = mapped_column(ForeignKey("endpoint.id"))
    failure_code: Mapped[str | None] = mapped_column(String(64))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    tenant: Mapped[Tenant] = relationship(back_populates="requests")
    policy: Mapped[RoutePolicy] = relationship(back_populates="requests")
    selected_endpoint: Mapped[Endpoint | None] = relationship()
    attempts: Mapped[list[Attempt]] = relationship(
        back_populates="request", order_by="Attempt.ordinal"
    )
    reservations: Mapped[list[Reservation]] = relationship(back_populates="request")
    exclusions: Mapped[list[DecisionExclusion]] = relationship(
        back_populates="request", order_by="DecisionExclusion.endpoint_id"
    )
    events: Mapped[list[EventOutbox]] = relationship(
        back_populates="request", order_by="EventOutbox.sequence"
    )


class Attempt(TimestampMixin, Base):
    __tablename__ = "attempt"
    __table_args__ = (
        UniqueConstraint("request_id", "ordinal", name="request_ordinal"),
        CheckConstraint("ordinal >= 0", name="nonnegative_ordinal"),
        CheckConstraint("input_tokens >= 0", name="nonnegative_input_tokens"),
        CheckConstraint("output_tokens >= 0", name="nonnegative_output_tokens"),
        CheckConstraint("cost_usd >= 0", name="nonnegative_cost"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("request.id"), nullable=False, index=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    endpoint_id: Mapped[str] = mapped_column(ForeignKey("endpoint.id"), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), default="pending", server_default="pending")
    ttft_ms: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(money_type())
    provider_request_id: Mapped[str | None] = mapped_column(String(256))
    failure_code: Mapped[str | None] = mapped_column(String(64))

    request: Mapped[Request] = relationship(back_populates="attempts")
    endpoint: Mapped[Endpoint] = relationship(back_populates="attempts")
    reservation: Mapped[Reservation | None] = relationship(
        back_populates="attempt", uselist=False
    )


class Reservation(TimestampMixin, Base):
    __tablename__ = "reservation"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "period"], ["budget.tenant_id", "budget.period"]
        ),
        CheckConstraint("state IN ('held', 'settled', 'voided')", name="valid_state"),
        CheckConstraint("reserved_usd >= 0", name="nonnegative_reserved"),
        CheckConstraint("settled_usd >= 0", name="nonnegative_settled"),
        CheckConstraint(
            "(state IN ('held', 'voided') AND settled_usd = 0) "
            "OR (state = 'settled' AND settled_usd <= reserved_usd)",
            name="valid_settlement",
        ),
        Index("ix_reservation_tenant_period", "tenant_id", "period"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("attempt.id"), nullable=False, unique=True
    )
    request_id: Mapped[str] = mapped_column(ForeignKey("request.id"), nullable=False)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), nullable=False)
    period: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="held", server_default="held")
    reserved_usd: Mapped[Decimal] = mapped_column(money_type(), nullable=False)
    settled_usd: Mapped[Decimal] = mapped_column(
        money_type(), default=Decimal(0), server_default="0", nullable=False
    )
    price_version: Mapped[int] = mapped_column(Integer, nullable=False)
    void_reason: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    attempt: Mapped[Attempt] = relationship(back_populates="reservation")
    request: Mapped[Request] = relationship(back_populates="reservations")
    budget: Mapped[Budget] = relationship(back_populates="reservations")


class DecisionExclusion(TimestampMixin, Base):
    __tablename__ = "decision_exclusion"

    request_id: Mapped[str] = mapped_column(ForeignKey("request.id"), primary_key=True)
    endpoint_id: Mapped[str] = mapped_column(ForeignKey("endpoint.id"), primary_key=True)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str] = mapped_column(
        String(32), default="eligibility", server_default="eligibility", nullable=False
    )

    request: Mapped[Request] = relationship(back_populates="exclusions")
    endpoint: Mapped[Endpoint] = relationship()


class EventOutbox(TimestampMixin, Base):
    __tablename__ = "event_outbox"
    __table_args__ = (
        UniqueConstraint("request_id", "sequence", name="request_sequence"),
        CheckConstraint("sequence >= 0", name="nonnegative_sequence"),
        CheckConstraint("schema_version > 0", name="positive_schema_version"),
        Index("ix_event_outbox_request_sequence", "request_id", "sequence"),
    )

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(ForeignKey("request.id"), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    event_type: Mapped[str] = mapped_column("type", String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        json_type(), default=dict, server_default="{}", nullable=False
    )
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)

    request: Mapped[Request] = relationship(back_populates="events")


class QualityFloor(TimestampMixin, Base):
    """An endpoint/task score imported from a cited evaluation run.

    Routing thresholds live in ``RoutePolicy.document['quality_floors']``; this
    table stores the versioned validation scores compared with those thresholds.
    """

    __tablename__ = "quality_floor"
    __table_args__ = (CheckConstraint("score BETWEEN 0 AND 1", name="valid_score"),)

    task_type: Mapped[str] = mapped_column(String(64), primary_key=True)
    endpoint_id: Mapped[str] = mapped_column(ForeignKey("endpoint.id"), primary_key=True)
    eval_run_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    score: Mapped[Decimal] = mapped_column(Numeric(6, 5), nullable=False)
    dataset_version: Mapped[str] = mapped_column(String(128), nullable=False)

    endpoint: Mapped[Endpoint] = relationship(back_populates="quality_floors")


class AuditEvent(Base):
    """Append-only administrative and operator-elevation audit record."""

    __tablename__ = "audit_event"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("tenant.id"))
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        json_type(), default=dict, server_default="{}", nullable=False
    )
    trace_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False
    )

    tenant: Mapped[Tenant | None] = relationship()


__all__ = [
    "Attempt",
    "AuditEvent",
    "Base",
    "Budget",
    "DecisionExclusion",
    "Endpoint",
    "EventOutbox",
    "GatewayKey",
    "PriceTable",
    "QualityFloor",
    "Request",
    "Reservation",
    "RoutePolicy",
    "Tenant",
    "money_type",
    "new_id",
    "utcnow",
]
