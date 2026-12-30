"""Conservative, deterministic server-side sensitivity classification.

These rules are deliberately not a model prediction.  They catch common
customer/regulated markers and fail toward a more restrictive class; tenants
with unknown or sensitive workloads should use a customer/regulated default.
"""

from __future__ import annotations

import re

from gateway.contracts import DataClass


_REGULATED_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b\d{3}-\d{2}-\d{4}\b",
        r"\bsocial\s+security\b|\bssn\b|\bpassport\b|\bdriver'?s\s+license\b",
        r"\bmedical\s+record\b|\bhealth\s+diagnosis\b|\bcredit\s+card\b|\bcard\s+number\b",
    )
)
_CUSTOMER_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
        r"\bcustomer\b|\baccount\b|\binvoice\b|\bsubscription\b|\bbilling\b",
        r"\bprivate\b|\bconfidential\b|\bphone\s*(?:number)?\s*[:#]?\s*\d+",
    )
)


def classify_server_data(text: str, default: DataClass) -> DataClass:
    """Return the server class before applying the client's raising hint."""

    if default == DataClass.REGULATED:
        return default
    if any(pattern.search(text) for pattern in _REGULATED_PATTERNS):
        return DataClass.REGULATED
    if default == DataClass.CUSTOMER:
        return default
    if any(pattern.search(text) for pattern in _CUSTOMER_PATTERNS):
        return DataClass.CUSTOMER
    return default


__all__ = ["classify_server_data"]
