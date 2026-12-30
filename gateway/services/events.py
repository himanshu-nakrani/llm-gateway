"""SSE framing shared by the streaming service and HTTP transport."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping


TERMINAL_EVENTS = frozenset({"done", "interrupted", "error"})


@dataclass(frozen=True)
class StreamEvent:
    name: str
    data: Mapping[str, Any]
    sequence: int

    def encode(self) -> str:
        payload = dict(self.data)
        payload["sequence"] = self.sequence
        encoded = json.dumps(payload, separators=(",", ":"), default=str)
        return f"event: {self.name}\ndata: {encoded}\n\n"
