"""The per-person overrides on a real Postgres: one row per person, written under its lock, removed with its person.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres; the baseline migration is applied first.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import psycopg
import pytest
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.access_control.store import PostgresAccessControlStore
from tai42_skeleton.operations.limits.store import PersonLimitsOverride, PostgresPersonLimits

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration

# Long enough that a lock wait is told apart from scheduling noise.
HOLD_SECONDS = 0.5


@pytest.fixture
async def person() -> str:
    require_real_pg("the person limits' table")
    reset_all_settings()
    await apply_platform_chains()
    return f"person-{uuid.uuid4().hex[:12]}"


async def test_a_person_s_row_is_written_read_cleared_and_removed(person: str) -> None:
    store = PostgresPersonLimits()
    assert await store.get(person) == PersonLimitsOverride()

    written = PersonLimitsOverride(
        max_open_sessions=2,
        network_reach="tools-only",
        environment_reach="base",
        share_with_everyone=False,
        max_publications=3,
        max_apps=1,
        max_publication_version_bytes=3_000_000_000,
        publish_not_live=True,
    )
    async with store.held(person) as held:
        assert held.override == PersonLimitsOverride()
        await held.put(written)
    assert await store.get(person) == written

    async with store.held(person) as held:
        assert held.override == written
        cleared = dict.fromkeys(("network_reach", "environment_reach", "share_with_everyone", "publish_not_live"))
        await held.put(held.override.model_copy(update={**cleared, "max_lifetime_seconds": 60}))
    assert await store.get(person) == PersonLimitsOverride(
        max_open_sessions=2,
        max_lifetime_seconds=60,
        max_publications=3,
        max_apps=1,
        max_publication_version_bytes=3_000_000_000,
    )

    await store.remove(person)
    assert await store.get(person) == PersonLimitsOverride()
    await store.remove(person)


async def test_every_override_is_read_in_person_order(person: str) -> None:
    store = PostgresPersonLimits()
    written = {
        f"{person}-a": PersonLimitsOverride(max_agents=3),
        f"{person}-b": PersonLimitsOverride(network_reach="tools-only", share_with_everyone=False),
    }
    for name in reversed(written):
        async with store.held(name) as held:
            await held.put(written[name])

    stored = await store.all_overrides()

    assert [(name, override) for name, override in stored.items() if name in written] == list(written.items())
    for name in written:
        await store.remove(name)


async def test_an_override_with_no_field_set_leaves_no_row(person: str) -> None:
    store = PostgresPersonLimits()
    async with store.held(person) as held:
        await held.put(PersonLimitsOverride(max_agents=3))
    async with store.held(person) as held:
        await held.put(PersonLimitsOverride())
    async with store.held(person) as held:
        assert held.override == PersonLimitsOverride()


async def test_a_block_that_raises_lands_nothing(person: str) -> None:
    store = PostgresPersonLimits()

    async def refused_write() -> None:
        async with store.held(person) as held:
            await held.put(PersonLimitsOverride(max_agents=3))
            raise RuntimeError("refused")

    with pytest.raises(RuntimeError):
        await refused_write()
    assert await store.get(person) == PersonLimitsOverride()


async def test_a_second_write_of_one_person_waits_for_the_first(person: str) -> None:
    store = PostgresPersonLimits()
    first_holds = asyncio.Event()
    order: list[str] = []

    async def first() -> None:
        async with store.held(person) as held:
            first_holds.set()
            await asyncio.sleep(HOLD_SECONDS)
            await held.put(PersonLimitsOverride(max_agents=3))
            order.append("first")

    async def second() -> None:
        await wait_reached(first_holds, "the first write's hold")
        async with store.held(person) as held:
            order.append("second")
            assert held.override == PersonLimitsOverride(max_agents=3)

    await asyncio.gather(first(), second())
    assert order == ["first", "second"]


async def test_a_write_waiting_for_the_one_that_clears_the_last_field_is_stored(person: str) -> None:
    store = PostgresPersonLimits()
    async with store.held(person) as held:
        await held.put(PersonLimitsOverride(max_agents=3))
    clearing_holds = asyncio.Event()

    async def clears() -> None:
        async with store.held(person) as held:
            clearing_holds.set()
            await asyncio.sleep(HOLD_SECONDS)
            await held.put(PersonLimitsOverride())

    async def sets(field: str) -> None:
        await wait_reached(clearing_holds, "the clearing write's hold")
        async with store.held(person) as held:
            await held.put(held.override.model_copy(update={field: 2}))

    await asyncio.gather(clears(), sets("max_open_sessions"), sets("max_agents"))
    assert await store.get(person) == PersonLimitsOverride(max_open_sessions=2, max_agents=2)


@pytest.mark.parametrize(
    "unadmitted",
    [
        {"max_agents": 0},
        {"environment_reach": "open"},
        {"max_publications": 0},
        {"max_apps": 0},
        {"max_publication_version_bytes": 0},
    ],
)
async def test_the_table_refuses_a_value_no_setting_admits(person: str, unadmitted: dict[str, Any]) -> None:
    store = PostgresPersonLimits()
    with pytest.raises(psycopg.errors.CheckViolation):
        async with store.held(person) as held:
            await held.put(PersonLimitsOverride.model_construct(**unadmitted))


async def test_a_limit_past_the_32_bit_range_is_stored(person: str) -> None:
    store = PostgresPersonLimits()
    written = PersonLimitsOverride(max_lifetime_seconds=3_000_000_000, max_agents=2_147_483_648)
    async with store.held(person) as held:
        await held.put(written)
    assert await store.get(person) == written
    await store.remove(person)


async def test_a_removal_on_a_transaction_s_connection_lands_with_that_transaction(person: str) -> None:
    store = PostgresPersonLimits()
    written = PersonLimitsOverride(max_agents=3)
    async with store.held(person) as held:
        await held.put(written)

    async def rolled_back_removal() -> None:
        async with PostgresAccessControlStore().principal_guard_txn() as guard:
            await store.remove(person, conn=guard.connection)
            raise RuntimeError("refused")

    with pytest.raises(RuntimeError):
        await rolled_back_removal()
    assert await store.get(person) == written

    async with PostgresAccessControlStore().principal_guard_txn() as guard:
        await store.remove(person, conn=guard.connection)
    assert await store.get(person) == PersonLimitsOverride()
