from decimal import Decimal

import pytest
from pydantic import ValidationError

from gateway.contracts import (
    DataClass,
    EndpointFacts,
    EndpointSpec,
    GenerateRequest,
    PolicyDocument,
    Price,
    ResolvedPolicy,
)
from gateway.domain import (
    classify_server_data,
    evaluate_eligibility,
    resolve_data_class,
    resolve_task_type,
)


def test_invalid_schema_and_duplicate_tools_are_rejected() -> None:
    with pytest.raises(ValidationError):
        GenerateRequest(policy="p", input="x", response_schema={"type": "invalid"})
    with pytest.raises(ValidationError):
        GenerateRequest(
            policy="p",
            input="x",
            tools=[{"name": "same"}, {"name": "same"}],
        )
    with pytest.raises(ValidationError):
        GenerateRequest(
            policy="p",
            input="x",
            tools=[{"name": "bad", "parameters": {"type": "array"}}],
        )


def test_server_classification_is_conservative_and_hint_cannot_relax() -> None:
    assert classify_server_data("ordinary public question", DataClass.PUBLIC) == DataClass.PUBLIC
    customer = classify_server_data("email customer@example.com", DataClass.PUBLIC)
    assert customer == DataClass.CUSTOMER
    assert resolve_data_class(customer, DataClass.PUBLIC) == DataClass.CUSTOMER
    assert classify_server_data("SSN 123-45-6789", DataClass.PUBLIC) == DataClass.REGULATED
    assert classify_server_data("ordinary", DataClass.CUSTOMER) == DataClass.CUSTOMER


def _policy() -> ResolvedPolicy:
    return ResolvedPolicy(
        name="faq-public",
        revision=1,
        document=PolicyDocument(
            eligible_endpoints=["endpoint"],
            quality_floors={"faq": 0.5, "general": 0.5},
            task_type="faq",
        ),
    )


def _facts() -> EndpointFacts:
    return EndpointFacts(
        endpoint=EndpointSpec(
            id="endpoint",
            provider="simulator",
            model="model",
            regions=(),
            data_classes=(DataClass.PUBLIC,),
            max_context=8192,
        ),
        price=Price("endpoint", 1, Decimal("1"), Decimal("1")),
        quality_scores={"faq": 1.0, "general": 1.0},
        rolling_ttft_ms=1,
    )


def test_unknown_task_uses_approved_general_and_empty_regions_are_unrestricted() -> None:
    policy = _policy()
    request = GenerateRequest(policy="faq-public", input="hello", task_type="unknown", region="eu-west")
    assert resolve_task_type(request, policy) == "general"
    result = evaluate_eligibility(request, policy, [_facts()], DataClass.PUBLIC)
    assert result.task_type == "general"
    assert [fact.endpoint.id for fact in result.eligible] == ["endpoint"]


def test_tool_and_schema_features_count_toward_context() -> None:
    policy = _policy()
    plain = GenerateRequest(policy="faq-public", input="hello")
    complex_request = GenerateRequest(
        policy="faq-public",
        input="hello",
        tools=[{"name": "lookup", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}],
        response_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
    )
    plain_result = evaluate_eligibility(plain, policy, [_facts()], DataClass.PUBLIC)
    complex_result = evaluate_eligibility(complex_request, policy, [_facts()], DataClass.PUBLIC)
    assert complex_result.input_tokens > plain_result.input_tokens
