from __future__ import annotations

import random
from dataclasses import replace
from decimal import Decimal
from functools import partial
from itertools import permutations

import pytest
from test_domain import make_fact, make_policy, make_request, rank_facts

from gateway.contracts import EndpointFacts, GenerateRequest, ResolvedPolicy, RoutingResult


def _policy(endpoint_ids: tuple[str, ...], **changes: object) -> ResolvedPolicy:
    values: dict[str, object] = {
        "eligible_endpoints": list(endpoint_ids),
        "quality_floors": {"general": 0.0},
    }
    values.update(changes)
    return make_policy(**values)


def _cost(fact: EndpointFacts, input_tokens: int, output_tokens: int) -> Decimal:
    assert fact.price is not None
    return (
        Decimal(input_tokens) * fact.price.input_per_mtok
        + Decimal(output_tokens) * fact.price.output_per_mtok
    ) / Decimal(1_000_000)


def _rank_with_healthy(invalid: EndpointFacts) -> RoutingResult:
    healthy = make_fact("healthy", input_price="100", output_price="100")
    policy = _policy(("invalid", "healthy"), fail_fast_on_deadline=True)
    _, result = rank_facts([invalid, healthy], policy=policy)
    return result


def _rank_key(
    fact: EndpointFacts,
    *,
    request: GenerateRequest,
    input_tokens: int,
) -> tuple[object, ...]:
    deadline_risk = fact.rolling_ttft_ms is None or fact.rolling_ttft_ms > request.first_token_ms
    return (
        deadline_risk,
        _cost(fact, input_tokens, request.max_output_tokens),
        fact.error_rate,
        fact.endpoint.id,
    )


def test_seeded_endpoint_permutations_preserve_route_and_exact_cost() -> None:
    # Arrange deterministic, valid candidates with distinct prices and health.
    rng = random.Random(0x5EED)
    for case in range(6):
        endpoint_ids = tuple(f"endpoint-{case}-{index}" for index in range(4))
        request = make_request(
            input=("abcd" * (case + 1)) + ("é" * case),
            max_output_tokens=1 + rng.randrange(128),
            first_token_ms=100,
        )
        facts = [
            make_fact(
                endpoint_id,
                quality=0.5 + rng.random() * 0.5,
                ttft=(20, 80, 120, 300)[(case + index) % 4],
                error_rate=rng.randrange(0, 100) / 1000,
                input_price=str(Decimal(rng.randrange(1, 30)) / 10),
                output_price=str(Decimal(rng.randrange(1, 30)) / 10),
                price_version=case * 10 + index + 1,
            )
            for index, endpoint_id in enumerate(endpoint_ids)
        ]
        policy = _policy(endpoint_ids, quality_floors={"general": 0.5})
        input_tokens = (len(request.input.encode("utf-8")) + 3) // 4

        expected = min(
            facts,
            key=partial(_rank_key, request=request, input_tokens=input_tokens),
        )
        expected_cost = _cost(expected, input_tokens, request.max_output_tokens)
        assert expected.price is not None

        # Act and assert every ordering against the independently computed route.
        for order in permutations(facts):
            _, result = rank_facts(list(order), request=request, policy=policy)

            assert result.selected is not None
            assert result.selected.endpoint.id == expected.endpoint.id
            assert result.estimated_cost == expected_cost
            assert result.price_version == expected.price.version


def test_endpoint_id_tie_break_is_stable_for_every_permutation() -> None:
    # Arrange candidates whose cost, error rate, and deadline risk all tie.
    endpoint_ids = ("delta", "alpha", "charlie", "bravo")
    facts = [
        make_fact(
            endpoint_id,
            input_price="1.25",
            output_price="2.50",
            error_rate=0.125,
            price_version=index + 1,
        )
        for index, endpoint_id in enumerate(endpoint_ids)
    ]
    request = make_request(input="abcd", max_output_tokens=100)
    policy = _policy(endpoint_ids, quality_floors={"general": 0.5})
    expected_cost = (Decimal(1) * Decimal("1.25") + Decimal(100) * Decimal("2.50")) / Decimal(
        1_000_000
    )

    for order in permutations(facts):
        # Act
        _, result = rank_facts(list(order), request=request, policy=policy)

        # Assert the lexical endpoint ID, not input position or price version, wins.
        assert result.selected is not None
        assert result.selected.endpoint.id == "alpha"
        assert result.estimated_cost == expected_cost
        assert result.price_version == 2
        assert {(item.endpoint_id, item.reason_code) for item in result.excluded} == {
            (endpoint_id, "endpoint_name_tie_break")
            for endpoint_id in endpoint_ids
            if endpoint_id != "alpha"
        }


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("quality", float("nan"), "quality_score_invalid"),
        ("quality", float("inf"), "quality_score_invalid"),
        ("quality", float("-inf"), "quality_score_invalid"),
        ("quality", -0.01, "quality_below_floor"),
        ("ttft", float("nan"), "deadline_risk"),
        ("ttft", float("inf"), "deadline_risk"),
        ("ttft", float("-inf"), "deadline_risk"),
        ("ttft", -1, "deadline_risk"),
        ("input_price", "NaN", "price_invalid"),
        ("input_price", "Infinity", "price_invalid"),
        ("input_price", "-Infinity", "price_invalid"),
        ("input_price", "-0.01", "price_invalid"),
        ("output_price", "NaN", "price_invalid"),
        ("output_price", "Infinity", "price_invalid"),
        ("output_price", "-Infinity", "price_invalid"),
        ("output_price", "-0.01", "price_invalid"),
        ("error_rate", float("nan"), "error_rate_invalid"),
        ("error_rate", float("inf"), "error_rate_invalid"),
        ("error_rate", float("-inf"), "error_rate_invalid"),
        ("error_rate", -0.01, "error_rate_invalid"),
    ],
)
def test_invalid_numeric_facts_fail_closed_before_selection(
    field: str, value: object, reason: str
) -> None:
    # Arrange an invalid cheap route beside a valid expensive route.
    invalid = make_fact("invalid", **{field: value})

    # Act
    result = _rank_with_healthy(invalid)

    # Assert the invalid candidate is excluded rather than ranked or dispatched.
    assert result.selected is not None
    assert result.selected.endpoint.id == "healthy"
    assert [(item.endpoint_id, item.reason_code, item.phase) for item in result.excluded] == [
        ("invalid", reason, "ranking")
    ]


def test_mismatched_price_endpoint_fails_closed_before_selection() -> None:
    # Arrange a price pinned to a different endpoint than the candidate.
    invalid = make_fact("invalid")
    assert invalid.price is not None
    invalid = replace(invalid, price=replace(invalid.price, endpoint_id="another-endpoint"))

    # Act
    result = _rank_with_healthy(invalid)

    # Assert
    assert result.selected is not None
    assert result.selected.endpoint.id == "healthy"
    assert [(item.endpoint_id, item.reason_code, item.phase) for item in result.excluded] == [
        ("invalid", "price_endpoint_mismatch", "ranking")
    ]


@pytest.mark.xfail(
    reason="PRODUCT-004: routing selects nonpositive price versions before ledger validation",
    strict=True,
)
@pytest.mark.parametrize("version", [0, -1], ids=["zero", "negative"])
def test_nonpositive_price_version_fails_closed_before_selection(version: int) -> None:
    # Arrange a price version which the ledger must reject as invalid.
    invalid = make_fact("invalid", price_version=version)

    # Act
    result = _rank_with_healthy(invalid)

    # Assert routing rejects it before a reservation can be attempted.
    assert result.selected is not None
    assert result.selected.endpoint.id == "healthy"
    assert any(
        item.endpoint_id == "invalid" and item.phase == "ranking" for item in result.excluded
    )


@pytest.mark.parametrize(
    "retry_after_ms",
    [
        pytest.param(
            -1,
            marks=pytest.mark.xfail(
                reason="PRODUCT-005: negative retry-after facts remain selectable",
                strict=True,
            ),
            id="negative",
        ),
        pytest.param(
            float("nan"),
            marks=pytest.mark.xfail(
                reason="PRODUCT-005: NaN retry-after facts remain selectable",
                strict=True,
            ),
            id="nan",
        ),
        pytest.param(float("inf"), id="infinite"),
        pytest.param(
            float("-inf"),
            marks=pytest.mark.xfail(
                reason="PRODUCT-005: negative-infinite retry-after facts remain selectable",
                strict=True,
            ),
            id="negative-infinite",
        ),
    ],
)
def test_invalid_retry_after_fact_fails_closed_before_selection(
    retry_after_ms: float,
) -> None:
    # Arrange malformed cooldown telemetry on an otherwise cheap route.
    invalid = make_fact("invalid", retry_after_ms=retry_after_ms)

    # Act
    result = _rank_with_healthy(invalid)

    # Assert malformed telemetry cannot make the route selectable.
    assert result.selected is not None
    assert result.selected.endpoint.id == "healthy"
    assert any(
        item.endpoint_id == "invalid" and item.phase == "ranking" for item in result.excluded
    )
