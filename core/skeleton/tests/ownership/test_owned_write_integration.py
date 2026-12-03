"""A REAL Postgres exercise of the owned write's owner-standing read against the principal guard.

Two owned writes hold their shares together; a guarded principal mutation waits for an owned
write in flight; an owned write that starts while the guard is held waits for it and reads the
standing it left; owned writes as many as the skeleton pool holds, each body leasing it, all
land, and so does a directory delete over as many owners. It is OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point
``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres. Without the opt-in the tests SKIP VISIBLY.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from typing import LiteralString

import pytest
from tai42_contract.ownership import KindNoun, OwnedKind, OwnerEndedError, OwnershipLevel
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import apply_migrations, component_store_settings
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.store import PostgresAccessControlStore
from tai42_skeleton.db import SKELETON_COMPONENT, skeleton_entry
from tai42_skeleton.ownership import standing as standing_module
from tai42_skeleton.ownership.standing import owned_write
from tai42_skeleton.storage.ownership import PostgresStoredFileOwnership, StoredFileOwnership
from tai42_skeleton.storage.stored_files import delete_stored_files

from .._fakes.stored_file_ownership import install_stored_file_ownership

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"
KIND = OwnedKind(level=OwnershipLevel.TEAM, key="widgets", noun=KindNoun(one="widget", many="widgets"))
# Long enough that a lock wait is told apart from scheduling noise.
HOLD_SECONDS = 0.5
# The skeleton pool's size for the tests that fill it: as many owned writes as it holds.
SMALL_POOL = 3
# Far under the pool's 30 s lease timeout: a body that waits for a connection a share holds fails it.
LAND_SECONDS = 5


async def _exec(sql: LiteralString, params: tuple = ()) -> None:
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute(sql, params)


@pytest.fixture
def small_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """The skeleton database's pools sized :data:`SMALL_POOL`, read at the next settings reset."""
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_MAX_CONNECTIONS", str(SMALL_POOL))


@pytest.fixture
async def principal(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres owned-write lock test is opt-in: set {_OPT_IN_ENV}=1 and point the "
            "TAI_DATABASE_DEFAULT_PG_* env at a live Postgres to run it (needs advisory locks — no fake)"
        )
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    monkeypatch.setattr(standing_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    user_id = f"it_{uuid.uuid4().hex[:12]}"
    await _add_principal(user_id)
    yield user_id
    await _exec("DELETE FROM access_control_principals WHERE user_id = %s", (user_id,))
    await release_loop_bound_resources()


async def _add_principal(user_id: str) -> None:
    await _exec(
        "INSERT INTO access_control_principals (user_id, kind, display_name) VALUES (%s, 'human', %s)",
        (user_id, user_id),
    )


async def _hold_owned_write(owner: str, entered: asyncio.Event) -> None:
    async with owned_write(KIND, owner):
        entered.set()
        await asyncio.sleep(HOLD_SECONDS)


async def test_two_owned_writes_hold_their_shares_together(principal: str):
    entered = asyncio.Event()
    holder = asyncio.create_task(_hold_owned_write(principal, entered))
    await entered.wait()

    loop = asyncio.get_running_loop()
    started = loop.time()
    async with owned_write(KIND, principal):
        waited = loop.time() - started
    await holder

    assert waited < HOLD_SECONDS / 2


async def test_a_guarded_mutation_waits_for_an_owned_write_in_flight(principal: str):
    entered = asyncio.Event()
    holder = asyncio.create_task(_hold_owned_write(principal, entered))
    await entered.wait()

    loop = asyncio.get_running_loop()
    started = loop.time()
    async with PostgresAccessControlStore().principal_guard_txn() as guard:
        waited = loop.time() - started
        assert await guard.delete(principal) == (False, True)
    await holder

    assert waited > HOLD_SECONDS / 2


async def test_an_owned_write_after_the_guard_reads_the_ended_standing(principal: str):
    entered = asyncio.Event()
    store = PostgresAccessControlStore()

    async def _remove() -> None:
        async with store.principal_guard_txn() as guard:
            assert await guard.delete(principal) == (False, True)
            entered.set()
            await asyncio.sleep(HOLD_SECONDS)

    ending = asyncio.create_task(_remove())
    await entered.wait()

    with pytest.raises(OwnerEndedError):
        async with owned_write(KIND, principal):
            pass
    assert ending.done()


@pytest.fixture
async def owners(small_pool: None, principal: str) -> AsyncIterator[list[str]]:
    """:data:`SMALL_POOL` live principals, the skeleton pool sized to them."""
    others = [f"it_{uuid.uuid4().hex[:12]}" for _ in range(SMALL_POOL - 1)]
    for user_id in others:
        await _add_principal(user_id)
    yield [principal, *others]
    await _exec("DELETE FROM access_control_principals WHERE user_id = ANY(%s)", (others,))


async def test_as_many_owned_writes_as_the_pool_holds_each_leasing_it_all_land(owners: list[str]):
    entered: list[str] = []
    all_entered = asyncio.Event()

    async def _write(owner: str) -> None:
        async with owned_write(KIND, owner):
            entered.append(owner)
            if len(entered) == len(owners):
                all_entered.set()
            await all_entered.wait()
            await _exec("SELECT 1")

    await asyncio.wait_for(asyncio.gather(*(_write(owner) for owner in owners)), LAND_SECONDS)

    assert sorted(entered) == sorted(owners)


async def test_a_directory_delete_over_as_many_owners_as_the_pool_holds_lands(
    monkeypatch: pytest.MonkeyPatch, owners: list[str]
):
    store = PostgresStoredFileOwnership()
    install_stored_file_ownership(monkeypatch, store)
    files = [(f"it/{owner}.txt", StoredFileOwnership(owner=owner)) for owner in owners]
    resource_ids = [resource_id for resource_id, _ in files]
    for resource_id, ownership in files:
        async with store.claim_or_hold(resource_id, ownership) as claim:
            assert not claim.records

    async def _delete_objects(standing: AbstractAsyncContextManager[None]) -> int:
        async with standing:
            return len(resource_ids)

    deleted = await asyncio.wait_for(delete_stored_files(files, _delete_objects), LAND_SECONDS)

    assert deleted == len(resource_ids)
    assert await store.get_many(resource_ids) == {}
