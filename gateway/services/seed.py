"""Idempotent local-simulator seed data.

Development credentials are configurable with ``GATEWAY_GENERATE_KEY`` and
``GATEWAY_ADMIN_KEY``.  The fallback values are explicitly DEV-ONLY defaults,
not production secrets; override them for every shared or non-local environment.
Only SHA-256 hashes are persisted.  Prices and quality scores below are synthetic
simulator fixtures, not live-provider prices or measured quality results.

Reseeding never resets budget availability or rewrites immutable policy/price
revisions.  Development key rows are updated so changing the environment rotates
their stored hashes without ever storing the plaintext credentials.
"""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from gateway.contracts import CachePolicy, PolicyDocument
from gateway.db import SessionFactory, session_factory_for
from gateway.models import (
    Budget,
    Endpoint,
    GatewayKey,
    PriceTable,
    QualityFloor,
    RoutePolicy,
    Tenant,
    utcnow,
)
from gateway.security import AuthenticationError, hash_gateway_key

_DEV_ONLY_GENERATE_DEFAULT = "dev-generate-key-0123456789abcdef0123456789abcdef"
_DEV_ONLY_ADMIN_DEFAULT = "dev-admin-key-0123456789abcdef0123456789abcdef"

TENANT_ID = "tenant-dev"
CUSTOMER_TENANT_ID = "tenant-dev-customer"
GENERATE_KEY_ID = "key-dev-generate"
ADMIN_KEY_ID = "key-dev-admin"


async def _insert_ignore(session: AsyncSession, model: Any, values: dict[str, Any]) -> None:
    await session.execute(pg_insert(model).values(**values).on_conflict_do_nothing())


def _policy(document: PolicyDocument) -> dict[str, Any]:
    return document.model_dump(mode="json")


def _faq_policy() -> PolicyDocument:
    return PolicyDocument(
        eligible_endpoints=["low-cost-a", "strong-b", "private-c"],
        data_class_rules={
            "public": ["low-cost-a", "strong-b", "private-c"],
            "customer": ["strong-b", "private-c"],
            "regulated": ["private-c"],
        },
        quality_floors={"faq": 0.80, "general": 0.70},
        default_quality_floor=0.70,
        budget_period="monthly",
        budget_reference="monthly",
        cache=CachePolicy(enabled=True, ttl_seconds=300, data_version="dev-faq-v1"),
        max_input_tokens=8192,
        max_output_tokens=4096,
        retry_budget=1,
        task_type="faq",
    )


def _customer_policy() -> PolicyDocument:
    return PolicyDocument(
        eligible_endpoints=["private-c"],
        data_class_rules={
            "public": [],
            "customer": ["private-c"],
            "regulated": ["private-c"],
        },
        quality_floors={"faq": 0.85, "general": 0.75},
        default_quality_floor=0.75,
        budget_period="monthly",
        budget_reference="monthly",
        cache=CachePolicy(enabled=False),
        max_input_tokens=8192,
        max_output_tokens=4096,
        retry_budget=0,
        task_type="faq",
    )


def _hash_seed_credential(name: str, key: str) -> str:
    try:
        return hash_gateway_key(key)
    except AuthenticationError as exc:
        raise AuthenticationError(f"{name} is invalid: {exc}") from exc


async def seed_database(bind: AsyncEngine | SessionFactory) -> None:
    """Insert or preserve local fixture rows in one Postgres transaction."""

    generate_key = os.environ.get("GATEWAY_GENERATE_KEY", _DEV_ONLY_GENERATE_DEFAULT)
    admin_key = os.environ.get("GATEWAY_ADMIN_KEY", _DEV_ONLY_ADMIN_DEFAULT)
    generate_hash = _hash_seed_credential("GATEWAY_GENERATE_KEY", generate_key)
    admin_hash = _hash_seed_credential("GATEWAY_ADMIN_KEY", admin_key)
    if generate_key == admin_key:
        raise ValueError("GATEWAY_GENERATE_KEY and GATEWAY_ADMIN_KEY must be distinct")
    sessions = session_factory_for(bind)

    async with sessions.begin() as session:
        for values in (
            {
                "id": TENANT_ID,
                "name": "Development tenant",
                "status": "active",
                "default_data_class": "public",
                "access_scope": "default",
                "quota_per_minute": 60,
                "logging_enabled": False,
            },
            {
                "id": CUSTOMER_TENANT_ID,
                "name": "Development customer tenant",
                "status": "active",
                "default_data_class": "customer",
                "access_scope": "default",
                "quota_per_minute": 60,
                "logging_enabled": False,
            },
        ):
            await _insert_ignore(session, Tenant, values)

        for key_id, name, key_hash, scopes in (
            (GENERATE_KEY_ID, "Local generate key", generate_hash, ["generate"]),
            (ADMIN_KEY_ID, "Local admin key", admin_hash, ["admin"]),
        ):
            statement = pg_insert(GatewayKey).values(
                id=key_id,
                tenant_id=TENANT_ID,
                name=name,
                key_hash=key_hash,
                scopes=scopes,
                status="active",
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[GatewayKey.id],
                    set_={
                        "key_hash": key_hash,
                        "scopes": scopes,
                        "status": "active",
                        "updated_at": utcnow(),
                    },
                )
            )

        for values in (
            {
                "id": "low-cost-a",
                "provider": "simulator",
                "model": "simulator-low-cost-a",
                "regions": [],
                "data_classes": ["public"],
                "max_context": 8192,
                "supports_tools": False,
                "supports_schema": False,
                "enabled": True,
            },
            {
                "id": "strong-b",
                "provider": "simulator",
                "model": "simulator-strong-b",
                "regions": [],
                "data_classes": ["public", "customer"],
                "max_context": 32768,
                "supports_tools": True,
                "supports_schema": True,
                "enabled": True,
            },
            {
                "id": "private-c",
                "provider": "simulator",
                "model": "simulator-private-c",
                "regions": [],
                "data_classes": ["customer", "regulated"],
                "max_context": 16384,
                "supports_tools": False,
                "supports_schema": True,
                "enabled": True,
            },
        ):
            await _insert_ignore(session, Endpoint, values)

        for name, document in (
            ("faq-public", _faq_policy()),
            ("customer-faq", _customer_policy()),
        ):
            await _insert_ignore(
                session,
                RoutePolicy,
                {
                    "name": name,
                    "revision": 1,
                    "document": _policy(document),
                    "cohort_percent": 100,
                    "is_current": True,
                    "created_by": "local-dev-seed",
                },
            )

        for endpoint_id, input_price, output_price in (
            ("low-cost-a", Decimal("2"), Decimal("8")),
            ("strong-b", Decimal("10"), Decimal("30")),
            ("private-c", Decimal("12"), Decimal("36")),
        ):
            await _insert_ignore(
                session,
                PriceTable,
                {
                    "endpoint_id": endpoint_id,
                    "version": 1,
                    "input_per_mtok": input_price,
                    "output_per_mtok": output_price,
                },
            )

        for endpoint_id, task_type, score in (
            ("low-cost-a", "faq", Decimal("0.82")),
            ("low-cost-a", "general", Decimal("0.70")),
            ("strong-b", "faq", Decimal("0.95")),
            ("strong-b", "general", Decimal("0.90")),
            ("private-c", "faq", Decimal("0.93")),
            ("private-c", "general", Decimal("0.88")),
        ):
            await _insert_ignore(
                session,
                QualityFloor,
                {
                    "task_type": task_type,
                    "endpoint_id": endpoint_id,
                    "eval_run_id": "dev-simulator-eval-v1",
                    "score": score,
                    "dataset_version": "dev-faq-v1",
                },
            )

        for tenant_id, limit in ((TENANT_ID, Decimal("100")), (CUSTOMER_TENANT_ID, Decimal("50"))):
            await _insert_ignore(
                session,
                Budget,
                {
                    "tenant_id": tenant_id,
                    "period": "monthly",
                    "limit_usd": limit,
                    "available_usd": limit,
                },
            )


__all__ = [
    "ADMIN_KEY_ID",
    "CUSTOMER_TENANT_ID",
    "GENERATE_KEY_ID",
    "TENANT_ID",
    "seed_database",
]
