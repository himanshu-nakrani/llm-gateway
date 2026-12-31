"""Canonical, tenant-scoped fingerprints for exact response caching."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

from gateway.contracts import DataClass, EndpointSpec, GenerateRequest, ResolvedPolicy

_FINGERPRINT_DOMAIN = "llm-gateway/exact-cache/v2"


def _input_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _endpoint_identity(endpoint: EndpointSpec) -> dict[str, object]:
    return {
        "id": endpoint.id,
        "provider": endpoint.provider,
        "model": endpoint.model,
        "regions": sorted(endpoint.regions),
        "data_classes": sorted(value.value for value in endpoint.data_classes),
        "max_context": endpoint.max_context,
        "supports_tools": endpoint.supports_tools,
        "supports_schema": endpoint.supports_schema,
        "enabled": endpoint.enabled,
    }


def request_fingerprint(
    *,
    tenant_id: str,
    access_scope: str,
    request: GenerateRequest,
    policy: ResolvedPolicy,
    data_class: DataClass,
    eligible_endpoint_ids: Sequence[str],
    eligible_endpoints: Sequence[EndpointSpec] | None = None,
) -> str:
    """Return a canonical SHA-256 key with no raw prompt text in its payload.

    Eligibility must be evaluated before calling this helper. The effective data
    class and sorted eligible endpoint IDs bind the key to that decision. Request-
    serving callers must also supply the eligible endpoint specifications so a
    provider, model, or configuration change cannot reuse an earlier response.
    """

    if not tenant_id:
        raise ValueError("tenant_id is required for cache isolation")

    normalized_request = request.model_dump(mode="json")
    raw_input = normalized_request.pop("input")
    normalized_request.pop("temperature")
    normalized_request.pop("seed")
    normalized_request.pop("response_schema")
    normalized_request["input_sha256"] = _input_hash(raw_input)
    endpoint_identities = None
    if eligible_endpoints is not None:
        endpoint_identities = [
            _endpoint_identity(endpoint)
            for endpoint in sorted(eligible_endpoints, key=lambda endpoint: endpoint.id)
        ]

    payload = {
        "domain": _FINGERPRINT_DOMAIN,
        "tenant_id": tenant_id,
        "access_scope": access_scope,
        "data_class": data_class.value,
        "normalized_request": normalized_request,
        "policy": {
            "name": policy.name,
            "revision": policy.revision,
            "cohort_percent": policy.cohort_percent,
            "is_current": policy.is_current,
            "document": policy.document.model_dump(mode="json"),
        },
        "cache_data_version": policy.document.cache.data_version,
        "sampling_settings": {
            "temperature": request.temperature,
            "seed": request.seed,
        },
        "response_schema": request.response_schema,
        "eligible_endpoint_ids": sorted(set(eligible_endpoint_ids)),
        "eligible_endpoints": endpoint_identities,
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


__all__ = ["request_fingerprint"]
