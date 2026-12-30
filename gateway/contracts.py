"""Shared contracts for the gateway's independent implementation slices.

The domain layer is deliberately independent of FastAPI and SQLAlchemy.  Money is
always Decimal; API serializers convert it to strings at the boundary.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, AsyncIterator, Mapping, Protocol, Sequence

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, field_validator


class DataClass(str, Enum):
    PUBLIC = "public"
    CUSTOMER = "customer"
    REGULATED = "regulated"


DATA_CLASS_RANK = {
    DataClass.PUBLIC: 0,
    DataClass.CUSTOMER: 1,
    DataClass.REGULATED: 2,
}


def effective_data_class(server: DataClass, hint: DataClass | None) -> DataClass:
    """A client hint may increase, but never decrease, sensitivity."""

    if hint is None:
        return server
    return hint if DATA_CLASS_RANK[hint] > DATA_CLASS_RANK[server] else server


def _validate_schema(value: dict[str, Any], field_name: str) -> None:
    try:
        encoded = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be JSON serializable") from exc
    if len(encoded.encode("utf-8")) > 100_000:
        raise ValueError(f"{field_name} exceeds the 100000-byte limit")
    try:
        Draft202012Validator.check_schema(value)
    except SchemaError as exc:
        raise ValueError(f"{field_name} is not a valid JSON Schema") from exc


class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=100_000)
    parameters: dict[str, Any] = Field(default_factory=dict)
    side_effect: bool = False

    @field_validator("parameters")
    @classmethod
    def validate_parameters(cls, value: dict[str, Any]) -> dict[str, Any]:
        _validate_schema(value, "tool parameters")
        if value.get("type") not in (None, "object"):
            raise ValueError("tool parameters must be an object JSON Schema")
        return value


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy: str = Field(min_length=1, max_length=128)
    input: str = Field(min_length=1, max_length=100_000)
    max_output_tokens: int = Field(default=256, ge=1, le=32_768)
    first_token_ms: int = Field(default=1500, ge=1, le=120_000)
    stream: bool = False
    data_class_hint: DataClass | None = None
    tools: list[ToolSpec] = Field(default_factory=list, max_length=32)
    response_schema: dict[str, Any] | None = None
    task_type: str | None = Field(default=None, max_length=64)
    region: str | None = Field(default=None, max_length=64)
    temperature: float = Field(default=0, ge=0, le=2)
    seed: int | None = None

    @field_validator("response_schema")
    @classmethod
    def validate_response_schema(
        cls, value: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if value is not None:
            _validate_schema(value, "response_schema")
        return value

    @field_validator("tools")
    @classmethod
    def validate_tool_names(cls, value: list[ToolSpec]) -> list[ToolSpec]:
        names = [tool.name for tool in value]
        if len(names) != len(set(names)):
            raise ValueError("tool names must be unique")
        return value


class CachePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    ttl_seconds: int = Field(default=300, ge=1, le=86_400)
    data_version: str = Field(default="default", min_length=1, max_length=128)
    deterministic_only: bool = True


class PolicyDocument(BaseModel):
    """Versioned, immutable routing policy document.

    data_class_rules maps a class to endpoint IDs.  An omitted class rule uses
    eligible_endpoints, while endpoint capabilities still apply.  Empty
    allowed_regions means that the policy adds no region restriction.
    """

    model_config = ConfigDict(extra="forbid")

    eligible_endpoints: list[str] = Field(min_length=1)
    data_class_rules: dict[DataClass, list[str]] = Field(default_factory=dict)
    allowed_regions: list[str] = Field(default_factory=list)
    quality_floors: dict[str, float] = Field(default_factory=dict)
    default_quality_floor: float = Field(default=0, ge=0, le=1)
    budget_period: str = Field(default="monthly", min_length=1, max_length=64)
    budget_reference: str | None = None
    cache: CachePolicy = Field(default_factory=CachePolicy)
    fail_fast_on_deadline: bool = False
    max_input_tokens: int = Field(default=8192, ge=1)
    max_output_tokens: int = Field(default=4096, ge=1)
    retry_budget: int = Field(default=1, ge=0, le=1)
    task_type: str = Field(default="general", min_length=1, max_length=64)


@dataclass(frozen=True)
class ResolvedPolicy:
    name: str
    revision: int
    document: PolicyDocument
    cohort_percent: int = 100
    is_current: bool = True


@dataclass(frozen=True)
class EndpointSpec:
    id: str
    provider: str
    model: str
    regions: tuple[str, ...] = ()
    data_classes: tuple[DataClass, ...] = (DataClass.PUBLIC,)
    max_context: int = 8192
    supports_tools: bool = False
    supports_schema: bool = False
    enabled: bool = True


@dataclass(frozen=True)
class Price:
    endpoint_id: str
    version: int
    input_per_mtok: Decimal
    output_per_mtok: Decimal


@dataclass(frozen=True)
class EndpointFacts:
    endpoint: EndpointSpec
    price: Price | None = None
    quality_scores: Mapping[str, float] = field(default_factory=dict)
    rolling_ttft_ms: float | None = None
    error_rate: float = 0.0
    circuit_open: bool = False
    retry_after_ms: int | None = None


@dataclass(frozen=True)
class Exclusion:
    endpoint_id: str
    reason_code: str
    phase: str = "eligibility"


@dataclass(frozen=True)
class EligibilityResult:
    eligible: tuple[EndpointFacts, ...]
    excluded: tuple[Exclusion, ...]
    input_tokens: int
    task_type: str
    data_class: DataClass


@dataclass(frozen=True)
class RoutingResult:
    selected: EndpointFacts | None
    eligible: tuple[str, ...]
    excluded: tuple[Exclusion, ...]
    estimated_cost: Decimal | None = None
    price_version: int | None = None
    selected_reason: str | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def __post_init__(self) -> None:
        if self.input_tokens < 0 or self.output_tokens < 0:
            raise ValueError("token usage cannot be negative")


@dataclass(frozen=True)
class ProviderResult:
    text: str
    usage: Usage | None
    finish_reason: str = "stop"
    provider_request_id: str | None = None


@dataclass(frozen=True)
class ProviderChunk:
    text: str = ""
    usage: Usage | None = None
    finish_reason: str | None = None


class ProviderFailure(Exception):
    """A classified provider error; adapters never retry internally."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after_ms: int | None = None,
        usage: Usage | None = None,
        status_code: int | None = None,
        explicit_rejection: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after_ms = retry_after_ms
        self.usage = usage
        self.status_code = status_code
        self.explicit_rejection = explicit_rejection


class ProviderAdapter(Protocol):
    async def generate(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> ProviderResult: ...

    def stream(
        self, endpoint: EndpointSpec, request: GenerateRequest, timeout_ms: int
    ) -> AsyncIterator[ProviderChunk]: ...


@dataclass(frozen=True)
class CacheEntry:
    tenant_id: str
    endpoint_id: str
    request_hash: str
    output: str
    usage: Usage
    data_version: str
    finish_reason: str = "stop"


class CacheStore(Protocol):
    async def get(self, key: str) -> CacheEntry | None: ...

    async def set(self, key: str, entry: CacheEntry, ttl_seconds: int) -> None: ...


@dataclass(frozen=True)
class Reservation:
    attempt_id: str
    state: str
    reserved_usd: Decimal
    settled_usd: Decimal
    price_version: int
    budget_period: str


class BudgetExceeded(Exception):
    pass


class BudgetStoreUnavailable(Exception):
    pass


class ReservationNotFound(Exception):
    pass


class Ledger(Protocol):
    async def reserve(
        self,
        *,
        tenant_id: str,
        period: str,
        request_id: str,
        attempt_id: str,
        amount: Decimal,
        price_version: int,
    ) -> Reservation: ...

    async def settle(
        self,
        *,
        attempt_id: str,
        actual: Decimal,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> Reservation: ...

    async def void(self, *, attempt_id: str, reason: str) -> Reservation: ...


__all__ = [
    "BudgetExceeded",
    "BudgetStoreUnavailable",
    "CacheEntry",
    "CachePolicy",
    "CacheStore",
    "DATA_CLASS_RANK",
    "DataClass",
    "EndpointFacts",
    "EndpointSpec",
    "EligibilityResult",
    "Exclusion",
    "GenerateRequest",
    "Ledger",
    "PolicyDocument",
    "Price",
    "ProviderAdapter",
    "ProviderChunk",
    "ProviderFailure",
    "ProviderResult",
    "Reservation",
    "ReservationNotFound",
    "ResolvedPolicy",
    "RoutingResult",
    "ToolSpec",
    "Usage",
    "effective_data_class",
]
