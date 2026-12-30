"""Explicit local migration/seed command: python -m gateway.bootstrap."""

from __future__ import annotations

import asyncio

from gateway.api.deps import build_runtime


async def main() -> None:
    service, _ = build_runtime()
    runtime = service.runtime
    if runtime is None:
        raise RuntimeError("runtime resources are not configured")
    await runtime.startup()
    await runtime.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
