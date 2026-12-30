"""Pure policy, eligibility, routing, and cache-key domain logic."""

from gateway.domain.cache import request_fingerprint
from gateway.domain.routing import (
    estimate_input_tokens,
    evaluate_eligibility,
    rank_eligible,
    resolve_data_class,
)

__all__ = [
    "estimate_input_tokens",
    "evaluate_eligibility",
    "rank_eligible",
    "request_fingerprint",
    "resolve_data_class",
]
