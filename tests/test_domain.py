from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from gateway.contracts import (
    CachePolicy,
    DataClass,
    EndpointFacts,
    EndpointSpec,
    GenerateRequest,
    PolicyDocument,
    Price,
    ResolvedPolicy,
)
from gateway.domain import (
    estimate_input_tokens,
    evaluate_eligibility,
    rank_eligible,
    request_fingerprint,
    resolve_data_class,
)


def make_request(**changes: object) -> GenerateRequest:
    values: dict[str, object] = {
        "policy": "faq-public",
        "input": "hello world",
        "max_output_tokens": 100,
        "first_token_ms": 100,
    }
    values.update(changes)
    return GenerateRequest(**values)  # type: ignore[arg-type]


def make_policy(**changes: object) -> ResolvedPolicy:
    values: dict[str, object] = {
        "eligible_endpoints": ["a", "b"],
        "quality_floors": {"general": 0.5},
    }
    values.update(changes)
    return ResolvedPolicy(
        name="faq-public",
        revision=11,
        document=PolicyDocument(**values),  # type: ignore[arg-type]
    )


def make_fact(
    endpoint_id: str = "a",
    *,
    quality: float | None = 0.9,
    ttft: float | None = 50.0,
    error_rate: float = 0.01,
    input_price: object = "1",
    output_price: object = "2",
    price_version: int = 3,
    circuit_open: bool = False,
    retry_after_ms: int | None = None,
    **endpoint_changes: object,
) -> EndpointFacts:
    endpoint_values: dict[str, object] = {
        "provider": "simulator",
        "model": f"model-{endpoint_id}",
        "regions": ("us", "eu"),
        "data_classes": (
            DataClass.PUBLIC,
            DataClass.CUSTOMER,
            DataClass.REGULATED,
        ),
        "max_context": 16_384,
        "supports_tools": True,
        "supports_schema": True,
        "enabled": True,
    }
    endpoint_values.update(endpoint_changes)
    endpoint = EndpointSpec(id=endpoint_id, **endpoint_values)  # type: ignore[arg-type]
    price = None
    if input_price is not None and output_price is not None:
        price = Price(
            endpoint_id=endpoint_id,
            version=price_version,
            input_per_mtok=Decimal(str(input_price)),
            output_per_mtok=Decimal(str(output_price)),
        )
    return EndpointFacts(
        endpoint=endpoint,
        price=price,
        quality_scores={} if quality is None else {"general": quality},
        rolling_ttft_ms=ttft,
        error_rate=error_rate,
        circuit_open=circuit_open,
        retry_after_ms=retry_after_ms,
    )


def rank_facts(
    facts: list[EndpointFacts],
    *,
    request: GenerateRequest | None = None,
    policy: ResolvedPolicy | None = None,
    server_data_class: DataClass = DataClass.PUBLIC,
):
    request = request or make_request()
    policy = policy or make_policy()
    eligibility = evaluate_eligibility(request, policy, facts, server_data_class)
    return eligibility, rank_eligible(request, policy, eligibility)


@pytest.mark.parametrize(
    ("server", "hint", "expected"),
    [
        (DataClass.PUBLIC, None, DataClass.PUBLIC),
        (DataClass.PUBLIC, DataClass.CUSTOMER, DataClass.CUSTOMER),
        (DataClass.CUSTOMER, DataClass.PUBLIC, DataClass.CUSTOMER),
        (DataClass.REGULATED, DataClass.CUSTOMER, DataClass.REGULATED),
        (DataClass.PUBLIC, DataClass.REGULATED, DataClass.REGULATED),
    ],
)
def test_data_class_hint_only_escalates(server, hint, expected) -> None:
    assert resolve_data_class(server, hint) == expected


def test_hint_escalation_controls_eligibility() -> None:
    request = make_request(data_class_hint=DataClass.REGULATED)
    facts = [
        make_fact("a", data_classes=(DataClass.PUBLIC, DataClass.CUSTOMER)),
        make_fact("b", data_classes=(DataClass.REGULATED,)),
    ]

    eligibility, _ = rank_facts(facts, request=request)

    assert eligibility.data_class == DataClass.REGULATED
    assert [fact.endpoint.id for fact in eligibility.eligible] == ["b"]
    assert [(item.endpoint_id, item.reason_code) for item in eligibility.excluded] == [
        ("a", "data_class_not_permitted")
    ]


def test_input_token_estimation_rounds_up_utf8_bytes() -> None:
    assert estimate_input_tokens("") == 0
    assert estimate_input_tokens("abcd") == 1
    assert estimate_input_tokens("abcde") == 2
    assert estimate_input_tokens("é") == 1


@pytest.mark.parametrize(
    ("reason", "request_changes", "policy_changes", "endpoint_changes", "server"),
    [
        ("policy_excludes_endpoint", {}, {"eligible_endpoints": ["b"]}, {}, DataClass.PUBLIC),
        ("endpoint_disabled", {}, {}, {"enabled": False}, DataClass.PUBLIC),
        (
            "data_class_not_permitted",
            {},
            {},
            {"data_classes": (DataClass.PUBLIC,)},
            DataClass.CUSTOMER,
        ),
        (
            "region_not_allowed",
            {"region": "us"},
            {},
            {"regions": ("eu",)},
            DataClass.PUBLIC,
        ),
        (
            "region_not_allowed",
            {},
            {"allowed_regions": ["eu"]},
            {"regions": ("us",)},
            DataClass.PUBLIC,
        ),
        ("context_too_long", {}, {}, {"max_context": 1}, DataClass.PUBLIC),
        (
            "tools_unsupported",
            {"tools": [{"name": "lookup"}]},
            {},
            {"supports_tools": False},
            DataClass.PUBLIC,
        ),
        (
            "schema_unsupported",
            {"response_schema": {"type": "object"}},
            {},
            {"supports_schema": False},
            DataClass.PUBLIC,
        ),
    ],
)
def test_major_eligibility_reason_codes(
    reason, request_changes, policy_changes, endpoint_changes, server
) -> None:
    eligibility, _ = rank_facts(
        [make_fact("a", **endpoint_changes)],
        request=make_request(**request_changes),
        policy=make_policy(**policy_changes),
        server_data_class=server,
    )

    assert eligibility.eligible == ()
    assert [
        (item.endpoint_id, item.reason_code, item.phase)
        for item in eligibility.excluded
    ] == [("a", reason, "eligibility")]


def test_per_class_policy_rules_narrow_global_membership() -> None:
    policy = make_policy(data_class_rules={DataClass.PUBLIC: ["b"]})

    eligibility, _ = rank_facts([make_fact("a"), make_fact("b")], policy=policy)

    assert [fact.endpoint.id for fact in eligibility.eligible] == ["b"]
    assert [(item.endpoint_id, item.reason_code) for item in eligibility.excluded] == [
        ("a", "data_class_not_permitted")
    ]


def test_quality_floor_precedes_cost() -> None:
    cheap_low_quality = make_fact(
        "a", quality=0.4, input_price="1", output_price="1"
    )
    expensive_high_quality = make_fact(
        "b", quality=0.9, input_price="5", output_price="5"
    )

    _, result = rank_facts([cheap_low_quality, expensive_high_quality])

    assert result.selected is not None
    assert result.selected.endpoint.id == "b"
    assert (result.excluded[0].endpoint_id, result.excluded[0].reason_code) == (
        "a",
        "quality_below_floor",
    )
    assert result.excluded[0].phase == "ranking"


def test_missing_quality_and_price_facts_fail_closed() -> None:
    policy = make_policy(quality_floors={}, default_quality_floor=0)
    healthy = make_fact("b")

    _, missing_quality = rank_facts(
        [make_fact("a", quality=None), healthy], policy=policy
    )
    _, missing_price = rank_facts(
        [make_fact("a", input_price=None), healthy], policy=policy
    )

    assert missing_quality.selected is not None
    assert missing_quality.selected.endpoint.id == "b"
    assert missing_quality.excluded[0].reason_code == "quality_score_missing"
    assert missing_price.selected is not None
    assert missing_price.selected.endpoint.id == "b"
    assert missing_price.excluded[0].reason_code == "price_missing"


def test_deadline_prefers_fast_route_even_when_slow_route_is_cheaper() -> None:
    slow_cheap = make_fact("a", ttft=200, input_price="1", output_price="1")
    fast_expensive = make_fact("b", ttft=50, input_price="5", output_price="5")

    _, result = rank_facts([slow_cheap, fast_expensive])

    assert result.selected is not None
    assert result.selected.endpoint.id == "b"
    assert result.selected_reason == "cheapest_eligible_above_quality_floor"
    assert (result.excluded[0].endpoint_id, result.excluded[0].reason_code) == (
        "a",
        "deadline_risk",
    )


def test_fail_fast_on_deadline_rejects_risky_routes() -> None:
    policy = make_policy(fail_fast_on_deadline=True)

    _, result = rank_facts([make_fact("a", ttft=101)], policy=policy)

    assert result.selected is None
    assert result.estimated_cost is None
    assert [(item.endpoint_id, item.reason_code) for item in result.excluded] == [
        ("a", "deadline_risk")
    ]


def test_deadline_risk_is_explicit_when_best_route_must_dispatch() -> None:
    slow_cheap = make_fact("a", ttft=200, input_price="1", output_price="1")
    slow_expensive = make_fact("b", ttft=300, input_price="5", output_price="5")

    _, result = rank_facts([slow_expensive, slow_cheap])

    assert result.selected is not None
    assert result.selected.endpoint.id == "a"
    assert result.selected_reason == "deadline_risk_accepted"
    assert (result.excluded[0].endpoint_id, result.excluded[0].reason_code) == (
        "b",
        "higher_estimated_cost",
    )


def test_missing_ttft_is_a_deadline_risk() -> None:
    _, result = rank_facts([make_fact("a", ttft=None)])

    assert result.selected is not None
    assert result.selected_reason == "deadline_risk_accepted"


def test_circuit_availability_is_checked_during_ranking() -> None:
    unavailable = make_fact("a", circuit_open=True, input_price="1", output_price="1")
    healthy = make_fact("b", input_price="5", output_price="5")

    eligibility, result = rank_facts([unavailable, healthy])

    assert [fact.endpoint.id for fact in eligibility.eligible] == ["a", "b"]
    assert result.selected is not None
    assert result.selected.endpoint.id == "b"
    assert (result.excluded[0].endpoint_id, result.excluded[0].reason_code) == (
        "a",
        "circuit_open",
    )


def test_estimated_cost_uses_input_output_and_pinned_price() -> None:
    expensive = make_fact("b", input_price="2", output_price="2", price_version=8)
    cheap = make_fact("a", input_price="1", output_price="1", price_version=4)

    eligibility, result = rank_facts([expensive, cheap], request=make_request(input="abcd"))

    assert eligibility.input_tokens == 1
    assert result.selected is not None
    assert result.selected.endpoint.id == "a"
    assert result.estimated_cost == Decimal("0.000101")
    assert result.price_version == 4
    assert (result.excluded[0].endpoint_id, result.excluded[0].reason_code) == (
        "b",
        "higher_estimated_cost",
    )
    assert result.excluded[0].phase == "ranking"


def test_equal_cost_uses_lower_error_rate() -> None:
    higher_error = make_fact("a", error_rate=0.2)
    lower_error = make_fact("b", error_rate=0.1)

    _, result = rank_facts([higher_error, lower_error])

    assert result.selected is not None
    assert result.selected.endpoint.id == "b"
    assert result.excluded[0].reason_code == "higher_error_rate"


def test_equal_cost_and_error_rate_uses_endpoint_name() -> None:
    _, result = rank_facts([make_fact("b"), make_fact("a")])

    assert result.selected is not None
    assert result.selected.endpoint.id == "a"
    assert (result.excluded[0].endpoint_id, result.excluded[0].reason_code) == (
        "b",
        "endpoint_name_tie_break",
    )


def fingerprint(
    *,
    tenant_id: str = "tenant-a",
    access_scope: str = "generate",
    request: GenerateRequest | None = None,
    policy: ResolvedPolicy | None = None,
    data_class: DataClass = DataClass.PUBLIC,
    endpoint_ids: tuple[str, ...] = ("a", "b"),
) -> str:
    return request_fingerprint(
        tenant_id=tenant_id,
        access_scope=access_scope,
        request=request or make_request(input="raw secret prompt"),
        policy=policy or make_policy(cache=CachePolicy(enabled=True, data_version="v1")),
        data_class=data_class,
        eligible_endpoint_ids=endpoint_ids,
    )


def test_fingerprint_is_canonical_and_isolates_tenant_and_scope() -> None:
    baseline = fingerprint(endpoint_ids=("b", "a", "a"))

    assert baseline == fingerprint(endpoint_ids=("a", "b"))
    assert len(baseline) == 64
    assert "raw secret prompt" not in baseline
    assert baseline != fingerprint(tenant_id="tenant-b")
    assert baseline != fingerprint(access_scope="admin")


def test_fingerprint_binds_every_cache_relevant_field() -> None:
    request = make_request(input="raw secret prompt", seed=7)
    policy = make_policy(cache=CachePolicy(enabled=True, data_version="v1"))
    baseline = fingerprint(request=request, policy=policy)
    changed_policy_document = policy.document.model_copy(
        update={"cache": CachePolicy(enabled=True, data_version="v2")}
    )
    changed_quality_policy = replace(
        policy,
        document=policy.document.model_copy(
            update={"quality_floors": {"general": 0.8}}
        ),
    )

    changed_keys = [
        fingerprint(request=make_request(input="different prompt", seed=7), policy=policy),
        fingerprint(request=make_request(input="raw secret prompt", seed=7, temperature=1), policy=policy),
        fingerprint(request=make_request(input="raw secret prompt", seed=8), policy=policy),
        fingerprint(
            request=make_request(
                input="raw secret prompt", seed=7, response_schema={"type": "object"}
            ),
            policy=policy,
        ),
        fingerprint(request=request, policy=replace(policy, revision=12)),
        fingerprint(
            request=request,
            policy=replace(policy, document=changed_policy_document),
        ),
        fingerprint(request=request, policy=changed_quality_policy),
        fingerprint(request=request, policy=policy, endpoint_ids=("a",)),
        fingerprint(request=request, policy=policy, data_class=DataClass.CUSTOMER),
    ]

    assert all(key != baseline for key in changed_keys)


def test_fingerprint_canonicalizes_json_but_keeps_prompt_text_exact() -> None:
    policy = make_policy(cache=CachePolicy(enabled=True, data_version="v1"))
    first_schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
    }
    second_schema = {
        "properties": {"b": {"type": "integer"}, "a": {"type": "string"}},
        "type": "object",
    }

    assert fingerprint(
        request=make_request(response_schema=first_schema), policy=policy
    ) == fingerprint(request=make_request(response_schema=second_schema), policy=policy)
    assert fingerprint(
        request=make_request(input="Café"), policy=policy
    ) != fingerprint(request=make_request(input="Cafe\u0301"), policy=policy)
