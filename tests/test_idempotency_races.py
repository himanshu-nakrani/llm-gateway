"""Real-Postgres idempotency races through the public generate API."""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from test_api import (
    OTHER_KEY,
    CountingAdapter,
    add_other_tenant,
    body,
    make_harness,
    post_generate,
)

from gateway.models import Attempt, Request, Reservation
from gateway.providers import SimulatorAdapter

DISPOSABLE_DATABASE_PREFIX = "llm_gateway_test"
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to the assigned disposable Postgres database",
)


@pytest.fixture(autouse=True)
def require_disposable_database() -> None:
    database = make_url(TEST_DATABASE_URL).database if TEST_DATABASE_URL else None
    if not database or not database.startswith(DISPOSABLE_DATABASE_PREFIX):
        pytest.fail(f"refusing to run idempotency races against {TEST_DATABASE_URL!r}")


def _synchronize_initial_lookups(harness: Any, parties: int) -> list[tuple[str, str, Any]]:
    """Hold both callers after their real initial lookup, before either can insert."""

    original = harness.store.get_request_by_idempotency
    barrier = asyncio.Barrier(parties)
    lock = asyncio.Lock()
    lookups = 0
    initial: list[tuple[str, str, Any]] = []

    async def synchronized_lookup(tenant_id: str, key: str) -> Any:
        nonlocal lookups
        row = await original(tenant_id, key)
        async with lock:
            lookups += 1
            is_initial = lookups <= parties
            if is_initial:
                initial.append((tenant_id, key, row))
        if is_initial:
            await barrier.wait()
        return row

    harness.store.get_request_by_idempotency = synchronized_lookup
    return initial


def _assert_initial_misses(
    lookups: list[tuple[str, str, Any]], *, tenants: set[str], key: str
) -> None:
    assert len(lookups) == 2
    assert {(tenant_id, lookup_key) for tenant_id, lookup_key, _row in lookups} == {
        (tenant_id, key) for tenant_id in tenants
    }
    assert all(row is None for _tenant_id, _key, row in lookups)


@pytest.mark.asyncio
async def test_conflicting_bodies_racing_on_one_key_have_one_winner_and_consistent_replay() -> None:
    # Arrange: both real initial lookups must miss before either insertion can proceed.
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        key = "conflicting-body-race"
        initial_lookups = _synchronize_initial_lookups(harness, parties=2)
        payloads = [
            body(input="first racing body", first_token_ms=30000),
            body(input="second racing body", first_token_ms=30000),
        ]
        async with harness.client() as client:
            # Act
            async with asyncio.timeout(30):
                responses = await asyncio.gather(
                    post_generate(client, payloads[0], key),
                    post_generate(client, payloads[1], key),
                )

            # Assert: exactly one body wins and the other receives a structured conflict.
            _assert_initial_misses(initial_lookups, tenants={"tenant-dev"}, key=key)
            assert sorted(response.status_code for response in responses) == [200, 409], [
                response.text for response in responses
            ]
            winner_index = next(
                index for index, response in enumerate(responses) if response.status_code == 200
            )
            loser_index = 1 - winner_index
            winner = responses[winner_index]
            conflict = responses[loser_index]
            expected_error = {
                "code": "idempotency_conflict",
                "message": "Idempotency-Key was already used for a different body",
                "reasons": [],
            }
            assert conflict.json()["error"] == expected_error
            assert isinstance(conflict.json()["correlation_id"], str)
            assert conflict.json()["correlation_id"]

            # Act: replay each body after the race has resolved.
            winner_replay = await post_generate(client, payloads[winner_index], key)
            loser_replay = await post_generate(client, payloads[loser_index], key)

            # Assert: replay returns the winner's exact response and preserves the conflict.
            assert winner_replay.status_code == 200, winner_replay.text
            assert winner_replay.json() == winner.json()
            assert loser_replay.status_code == 409, loser_replay.text
            assert loser_replay.json()["error"] == expected_error

        assert provider.calls == 1
        async with harness.sessions() as session:
            requests = list(
                (
                    await session.scalars(
                        select(Request).where(
                            Request.tenant_id == "tenant-dev",
                            Request.idempotency_key == key,
                        )
                    )
                ).all()
            )
            attempts = list((await session.scalars(select(Attempt))).all())
            reservations = list((await session.scalars(select(Reservation))).all())

        assert len(requests) == 1
        assert len(attempts) == 1
        assert len(reservations) == 1
        assert requests[0].id == winner.json()["request_id"]
        assert requests[0].status == "succeeded"
        assert attempts[0].request_id == requests[0].id
        assert reservations[0].request_id == requests[0].id


@pytest.mark.asyncio
async def test_same_key_racing_across_tenants_remains_independent() -> None:
    # Arrange: equal keys and different bodies must not share admission or replay state.
    provider = CountingAdapter(SimulatorAdapter())
    async with make_harness(provider=provider) as harness:
        await add_other_tenant(harness)
        key = "cross-tenant-shared-key"
        initial_lookups = _synchronize_initial_lookups(harness, parties=2)
        payloads = [
            body(input="development tenant body", first_token_ms=30000),
            body(input="other tenant body", first_token_ms=30000),
        ]
        async with harness.client() as client:
            # Act
            async with asyncio.timeout(30):
                responses = await asyncio.gather(
                    post_generate(client, payloads[0], key),
                    post_generate(client, payloads[1], key, token=OTHER_KEY),
                )

            # Assert: both tenants win independently and dispatch exactly once each.
            _assert_initial_misses(
                initial_lookups,
                tenants={"tenant-dev", "tenant-other"},
                key=key,
            )
            assert [response.status_code for response in responses] == [200, 200], [
                response.text for response in responses
            ]
            assert responses[0].json()["request_id"] != responses[1].json()["request_id"]
            assert responses[0].json()["output"] != responses[1].json()["output"]

            # Act: each tenant replays its own body under the same key.
            replays = await asyncio.gather(
                post_generate(client, payloads[0], key),
                post_generate(client, payloads[1], key, token=OTHER_KEY),
            )

            # Assert: each replay is isolated to its own tenant's original response.
            assert [response.status_code for response in replays] == [200, 200]
            assert [response.json() for response in replays] == [
                response.json() for response in responses
            ]

        assert provider.calls == 2
        async with harness.sessions() as session:
            requests = list(
                (await session.scalars(select(Request).where(Request.idempotency_key == key))).all()
            )
            attempts = list((await session.scalars(select(Attempt))).all())
            reservations = list((await session.scalars(select(Reservation))).all())

        assert len(requests) == 2
        assert len(attempts) == 2
        assert len(reservations) == 2
        assert {row.tenant_id for row in requests} == {"tenant-dev", "tenant-other"}
        assert {row.id for row in requests} == {
            response.json()["request_id"] for response in responses
        }
        assert all(row.status == "succeeded" for row in requests)
        assert {row.request_id for row in attempts} == {row.id for row in requests}
        assert {row.request_id for row in reservations} == {row.id for row in requests}
