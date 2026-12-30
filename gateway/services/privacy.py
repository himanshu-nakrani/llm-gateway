"""Body redaction and retention helpers for the optional debugging path."""

from __future__ import annotations

import re
from datetime import datetime, timezone


_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+")
_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|secret|password|token)(\s*[:=]\s*)([^\s,;]+)"
)
_RAW_KEY = re.compile(r"\b(?:sk|pk)_[A-Za-z0-9_-]{8,}\b")


def redact_text(text: str) -> str:
    """Redact common credential shapes without storing prompt content."""

    text = _BEARER.sub("Bearer [redacted]", text)
    text = _ASSIGNMENT.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[redacted]", text
    )
    return _RAW_KEY.sub("[redacted]", text)


def expired(value: datetime | None, now: datetime) -> bool:
    if value is None:
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value <= now


__all__ = ["expired", "redact_text"]
