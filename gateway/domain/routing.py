"""Deterministic eligibility and ranking rules for generation requests."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite

from gateway.contracts import (
    DataClass,
    EndpointFacts,
    EligibilityResult,
    Exclusion,
    GenerateRequest,
    Price,
    ResolvedPolicy,
    RoutingResult,
    effective_data_class,
)

_TOKENS_PER_MILLION = Decimal(1_000_000)


def resolve_data_class(server_data_class: DataClass, hint: DataClass | None) -> DataClass:
    """Resolve a client hint without ever relaxing the server classification."""

    return effective_data_class(server_data_class, hint)


def resolve_task_type(request: GenerateRequest, policy: ResolvedPolicy) -> str:
    """Resolve declared intent only to task types approved by the policy."""

    document = policy.document
    floors = document.quality_floors
    declared = request.task_type
    if declared is not None:
        if declared in floors or declared == document.task_type:
            return declared
        return "general" if "general" in floors else document.task_type
    if document.task_type in floors or not floors:
        return document.task_type
    if policy.name.startswith("faq-") and "faq" in floors:
        return "faq"
    return "general" if "general" in floors else document.task_type


def estimate_input_tokens(text: str) -> int:
    """Estimate tokens deterministically from UTF-8 bytes, rounding up.

    The four-bytes-per-token heuristic is deliberately dependency-free. Rounding
    up ensures a fractional estimate never rounds down across a context limit.
    """

    if not text:
        return 0
    return (len(text.encode("utf-8")) + 3) // 4


def estimate_request_input_tokens(request: GenerateRequest) -> int:
    """Include validated tool and schema complexity in context accounting."""

    total = estimate_input_tokens(request.input)
    for tool in request.tools:
        total += estimate_input_tokens(tool.name)
        total += estimate_input_tokens(tool.description or "")
        total += estimate_input_tokens(
            json.dumps(tool.parameters, sort_keys=True, separators=(",", ":"))
        )
    if request.response_schema is not None:
        total += estimate_input_tokens(
            json.dumps(request.response_schema, sort_keys=True, separators=(",", ":"))
        )
    return total


def _region_allowed(
    request: GenerateRequest, policy: ResolvedPolicy, facts: EndpointFacts
) -> bool:
    endpoint_regions = set(facts.endpoint.regions)
    policy_regions = set(policy.document.allowed_regions)

    if request.region is not None:
        if endpoint_regions and request.region not in endpoint_regions:
            return False
        if policy_regions and request.region not in policy_regions:
            return False
        return True

    # With no requested region, an endpoint must have at least one region the
    # policy permits. Empty endpoint/policy region lists impose no restriction
    # when the policy itself has no region allow-list.
    return not policy_regions or bool(endpoint_regions & policy_regions)


def evaluate_eligibility(
    request: GenerateRequest,
    policy: ResolvedPolicy,
    facts: Sequence[EndpointFacts],
    server_data_class: DataClass,
) -> EligibilityResult:
    """Apply all policy and endpoint capability checks before ranking/cache."""

    document = policy.document
    data_class = resolve_data_class(server_data_class, request.data_class_hint)
    input_tokens = estimate_request_input_tokens(request)
    task_type = resolve_task_type(request, policy)
    eligible: list[EndpointFacts] = []
    excluded: list[Exclusion] = []

    for fact in facts:
        endpoint = fact.endpoint
        reason: str | None = None

        if endpoint.id not in document.eligible_endpoints:
            reason = "policy_excludes_endpoint"
        elif not endpoint.enabled:
            reason = "endpoint_disabled"
        elif data_class not in endpoint.data_classes:
            reason = "data_class_not_permitted"
        elif (
            data_class in document.data_class_rules
            and endpoint.id not in document.data_class_rules[data_class]
        ):
            reason = "data_class_not_permitted"
        elif not _region_allowed(request, policy, fact):
            reason = "region_not_allowed"
        elif (
            input_tokens > document.max_input_tokens
            or request.max_output_tokens > document.max_output_tokens
            or input_tokens + request.max_output_tokens > endpoint.max_context
        ):
            reason = "context_too_long"
        elif request.tools and not endpoint.supports_tools:
            reason = "tools_unsupported"
        elif request.response_schema is not None and not endpoint.supports_schema:
            reason = "schema_unsupported"

        if reason is None:
            eligible.append(fact)
        else:
            excluded.append(Exclusion(endpoint.id, reason))

    return EligibilityResult(
        eligible=tuple(eligible),
        excluded=tuple(excluded),
        input_tokens=input_tokens,
        task_type=task_type,
        data_class=data_class,
    )


@dataclass(frozen=True)
class _Candidate:
    facts: EndpointFacts
    estimated_cost: Decimal
    deadline_risk: bool


def _estimated_cost(input_tokens: int, max_output_tokens: int, price: Price) -> Decimal:
    return (
        Decimal(input_tokens) * price.input_per_mtok
        + Decimal(max_output_tokens) * price.output_per_mtok
    ) / _TOKENS_PER_MILLION


def _loser_reason(selected: _Candidate, loser: _Candidate) -> str:
    if not selected.deadline_risk and loser.deadline_risk:
        return "deadline_risk"
    if loser.estimated_cost > selected.estimated_cost:
        return "higher_estimated_cost"
    if loser.facts.error_rate > selected.facts.error_rate:
        return "higher_error_rate"
    return "endpoint_name_tie_break"


def rank_eligible(
    request: GenerateRequest,
    policy: ResolvedPolicy,
    eligibility: EligibilityResult,
) -> RoutingResult:
    """Rank capability-eligible endpoints, failing closed on missing facts."""

    document = policy.document
    floor = document.quality_floors.get(
        eligibility.task_type, document.default_quality_floor
    )
    excluded = list(eligibility.excluded)
    candidates: list[_Candidate] = []

    for fact in eligibility.eligible:
        endpoint_id = fact.endpoint.id
        quality = fact.quality_scores.get(eligibility.task_type)
        if quality is None:
            excluded.append(Exclusion(endpoint_id, "quality_score_missing", "ranking"))
            continue
        if not isfinite(quality):
            excluded.append(Exclusion(endpoint_id, "quality_score_invalid", "ranking"))
            continue
        if quality < floor:
            excluded.append(Exclusion(endpoint_id, "quality_below_floor", "ranking"))
            continue

        ttft = fact.rolling_ttft_ms
        deadline_risk = (
            ttft is None
            or not isfinite(ttft)
            or ttft < 0
            or ttft > request.first_token_ms
        )
        if deadline_risk and document.fail_fast_on_deadline:
            excluded.append(Exclusion(endpoint_id, "deadline_risk", "ranking"))
            continue

        if fact.circuit_open:
            excluded.append(Exclusion(endpoint_id, "circuit_open", "ranking"))
            continue
        if fact.retry_after_ms is not None and fact.retry_after_ms > 0:
            excluded.append(Exclusion(endpoint_id, "endpoint_cooldown", "ranking"))
            continue

        price = fact.price
        if price is None:
            excluded.append(Exclusion(endpoint_id, "price_missing", "ranking"))
            continue
        if price.endpoint_id != endpoint_id:
            excluded.append(Exclusion(endpoint_id, "price_endpoint_mismatch", "ranking"))
            continue
        if (
            not price.input_per_mtok.is_finite()
            or not price.output_per_mtok.is_finite()
            or price.input_per_mtok < 0
            or price.output_per_mtok < 0
        ):
            excluded.append(Exclusion(endpoint_id, "price_invalid", "ranking"))
            continue
        if not isfinite(fact.error_rate) or fact.error_rate < 0:
            excluded.append(Exclusion(endpoint_id, "error_rate_invalid", "ranking"))
            continue

        candidates.append(
            _Candidate(
                facts=fact,
                estimated_cost=_estimated_cost(
                    eligibility.input_tokens, request.max_output_tokens, price
                ),
                deadline_risk=deadline_risk,
            )
        )

    eligible_ids = tuple(fact.endpoint.id for fact in eligibility.eligible)
    if not candidates:
        return RoutingResult(
            selected=None,
            eligible=eligible_ids,
            excluded=tuple(excluded),
        )

    candidates.sort(
        key=lambda candidate: (
            candidate.deadline_risk,
            candidate.estimated_cost,
            candidate.facts.error_rate,
            candidate.facts.endpoint.id,
        )
    )
    selected = candidates[0]
    for loser in candidates[1:]:
        excluded.append(
            Exclusion(
                loser.facts.endpoint.id,
                _loser_reason(selected, loser),
                "ranking",
            )
        )

    price = selected.facts.price
    assert price is not None  # Established by the candidate filter above.
    return RoutingResult(
        selected=selected.facts,
        eligible=eligible_ids,
        excluded=tuple(excluded),
        estimated_cost=selected.estimated_cost,
        price_version=price.version,
        selected_reason=(
            "deadline_risk_accepted"
            if selected.deadline_risk
            else "cheapest_eligible_above_quality_floor"
        ),
    )


__all__ = [
    "estimate_input_tokens",
    "estimate_request_input_tokens",
    "evaluate_eligibility",
    "rank_eligible",
    "resolve_data_class",
    "resolve_task_type",
]
