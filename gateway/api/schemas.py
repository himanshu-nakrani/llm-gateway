"""HTTP schemas.  Decimal values cross the API as strings."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from gateway.contracts import DataClass, PolicyDocument


class APIModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RouteView(APIModel):
    endpoint: str
    model: str


class ExclusionView(APIModel):
    endpoint: str
    reason: str
    phase: str = "eligibility"


class DecisionView(APIModel):
    policy: str
    policy_revision: int
    task_type: str
    data_class: DataClass
    eligible: list[str] = Field(default_factory=list)
    excluded: list[ExclusionView] = Field(default_factory=list)
    selected_reason: str | None = None


class CacheView(APIModel):
    status: str
    reason: str | None = None


class UsageView(APIModel):
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_reserved_usd: str | None = None
    settled_usd: str | None = None


class GenerateResponse(APIModel):
    request_id: str
    route: RouteView | None = None
    decision: DecisionView
    cache: CacheView
    output: str | None = None
    usage: UsageView | None = None
    correlation_id: str
    status: str


class AttemptView(APIModel):
    ordinal: int
    endpoint: str
    outcome: str
    ttft_ms: int | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reserved_usd: str | None = None
    settled_usd: str | None = None
    reservation_state: str | None = None
    price_version: int | None = None


class RequestView(APIModel):
    request_id: str
    tenant_id: str
    policy: str
    policy_revision: int
    task_type: str
    data_class: DataClass
    status: str
    route: RouteView | None = None
    decision: DecisionView
    cache: CacheView
    attempts: list[AttemptView] = Field(default_factory=list)
    usage: UsageView | None = None
    output: str | None = None
    correlation_id: str
    trace_id: str
    created_at: datetime | None = None


class PolicyView(APIModel):
    name: str
    revision: int
    document: PolicyDocument
    cohort_percent: int
    is_current: bool
    deployment_version: int
    created_by: str
    created_at: datetime | None = None


class PolicyListResponse(APIModel):
    policies: list[PolicyView]


class PolicyWriteRequest(APIModel):
    document: PolicyDocument
    base_revision: int = Field(ge=0)
    base_deployment_version: int | None = Field(default=None, ge=0)
    cohort_percent: int | None = Field(default=None, ge=0, le=100)
    activate_revision: int | None = Field(default=None, ge=1)


class PolicyWriteResponse(APIModel):
    name: str
    revision: int
    cohort_percent: int
    is_current: bool
    deployment_version: int


class RollbackRequest(APIModel):
    activate_revision: int = Field(ge=1)
    base_revision: int | None = Field(default=None, ge=0)
    base_deployment_version: int | None = Field(default=None, ge=0)


class AggregateView(APIModel):
    tenant_id: str
    period: str
    requests: int = 0
    errors: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    cache_bypassed: int = 0
    cache_not_attempted: int = 0
    spend_usd: str = "0"
    held_usd: str = "0"
    ttft_avg_ms: float | None = None
    p50_ttft_ms: float | None = None
    p95_ttft_ms: float | None = None
    latency_avg_ms: float | None = None
    p50_latency_ms: float | None = None
    p95_latency_ms: float | None = None


class AggregateListResponse(APIModel):
    aggregates: list[AggregateView]


class ErrorDetail(APIModel):
    code: str
    message: str
    reasons: list[Any] = Field(default_factory=list)


class ErrorResponse(APIModel):
    error: ErrorDetail
    correlation_id: str
