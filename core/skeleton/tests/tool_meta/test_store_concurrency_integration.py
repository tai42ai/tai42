"""REAL Postgres concurrency tests for the tool_meta overlay: ``merge_meta``, and the folder tree's writers.

Two crossing folder moves must leave one refused and no loop, and a folder deleted while
another writer places something in it must leave each act done or refused by its own error.

Reproduces the concurrent-boot seed crash: two serve workers apply the same preset seed
against one shared Postgres, so ``merge_meta`` (the seed's placement write) can run
concurrently with ``delete_meta`` (the preset-create clean-slate cascade a sibling worker
runs) against the SAME pre-existing overlay row.

``merge_meta`` must survive that race. The bug it guards: an ``INSERT ... ON CONFLICT DO
NOTHING`` does NOT lock a pre-existing conflicting row, so a concurrent ``delete_meta``
could delete it in the window before a follow-up ``SELECT ... FOR UPDATE``, leaving the
locked read with zero rows — ``RuntimeError: expected a row from a RETURNING statement,
got none``, the exact signature that made ``serve-b`` exit early (code 3). The fixed
primitive locks the row in the upsert itself (``ON CONFLICT DO UPDATE ... RETURNING``), so
a concurrent delete blocks instead of racing, and a delete that already committed just
re-materializes a clean base.

This needs real Postgres row locking — there is no fake here. It needs a live backend: set
``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, the test fails.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
from tai42_contract.tool_meta import FolderCycleError, FolderNotEmptyError, FolderNotFoundError
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

import tai42_skeleton.tool_meta.store as tool_meta_store
import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.tool_meta.store import PostgresToolMetaStore
from tai42_skeleton.versioning.store import PostgresVersionedStore

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration


@pytest.fixture
async def real_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresToolMetaStore, str]]:
    require_real_pg("real row locking")
    # The suite-wide autouse fixture points the store's ``client_ctx`` at the in-memory
    # tool_meta fake so the offline suite never opens Postgres; this test needs the REAL
    # thing (a fake cannot exhibit the row-lock race), so restore the genuine seam.
    monkeypatch.setattr(tool_meta_store, "client_ctx", client_ctx)
    # Rebuild the cached settings so ``TAI_DATABASE_DEFAULT_PG_*`` from the environment is read.
    reset_all_settings()
    await apply_platform_chains()
    # A unique tool name confines the test to its own row.
    tool_name = f"seed_race_it_{uuid.uuid4().hex}"
    try:
        yield PostgresToolMetaStore(), tool_name
    finally:
        await execute_store_sql("DELETE FROM tool_meta WHERE tool_name LIKE %s", (f"{tool_name}%",))
        await execute_store_sql("DELETE FROM tool_folders WHERE name LIKE %s", (f"{tool_name}%",))


async def test_merge_meta_survives_concurrent_delete_no_returning_none(real_store):
    """A ``merge_meta`` racing a ``delete_meta`` on the same PRE-EXISTING row must never
    raise ``RuntimeError: expected a row from a RETURNING statement, got none`` — the
    concurrent-boot signature that exited ``serve-b`` early. On the unfixed primitive
    (``INSERT ... ON CONFLICT DO NOTHING`` + ``SELECT ... FOR UPDATE``) the delete slips
    into the unlocked window and the locked read finds zero rows; each iteration reds with
    ~93% probability, so a handful reproduce it near-certainly. The fixed primitive locks
    the row in the upsert, so every merge either completes or re-materializes a clean base."""
    store, tool_name = real_store

    for _ in range(25):
        # The row PRE-EXISTS this iteration — the case where a naive ``DO NOTHING`` insert
        # takes no lock, leaving the follow-up locked read exposed to a concurrent delete.
        await store.merge_meta(tool_name, patch={"tags": ["palette"]})

        async def _merge() -> None:
            await store.merge_meta(tool_name, patch={"display_name": "Send message"})

        async def _delete() -> None:
            await store.delete_meta(tool_name)

        # Both hit one shared Postgres on separate pooled connections — real concurrency,
        # not a simulated interleave. The merge must not raise.
        await asyncio.gather(_merge(), _delete())

    # After the race the primitive is still sound: a final merge lands the seed's placement
    # and reads back exactly one coherent row.
    record = await store.merge_meta(tool_name, patch={"display_name": "Send message", "tags": ["palette"]})
    assert record.tool_name == tool_name
    assert record.display_name == "Send message"
    assert record.tags == ["palette"]


async def test_of_two_crossing_moves_one_is_refused(real_store):
    store, token = real_store
    for turn in range(25):
        a = await store.create_folder(f"{token}_a{turn}")
        b = await store.create_folder(f"{token}_b{turn}")
        outcomes = await asyncio.gather(
            store.move_folder(a.id, b.id), store.move_folder(b.id, a.id), return_exceptions=True
        )
        assert [type(outcome) for outcome in outcomes if isinstance(outcome, BaseException)] == [FolderCycleError]
        parents = {folder.id: folder.parent_id for folder in await store.list_folders()}
        assert sorted([parents[a.id] is None, parents[b.id] is None]) == [False, True]


async def test_of_three_moves_closing_a_ring_one_is_refused(real_store):
    store, token = real_store
    for turn in range(10):
        ring = [(await store.create_folder(f"{token}_r{turn}_{place}")).id for place in range(3)]
        outcomes = await asyncio.gather(
            *(store.move_folder(ring[place], ring[(place + 1) % 3]) for place in range(3)), return_exceptions=True
        )
        assert [type(outcome) for outcome in outcomes if isinstance(outcome, BaseException)] == [FolderCycleError]


async def test_a_folder_deleted_while_something_is_placed_in_it_is_kept_or_unknown(real_store):
    store, token = real_store
    for turn in range(25):
        folder = await store.create_folder(f"{token}_d{turn}")
        deleted, child, row = await asyncio.gather(
            store.delete_folder(folder.id),
            store.create_folder(f"{token}_c{turn}", folder.id),
            store.merge_meta(f"{token}_{turn}", patch={"folder_id": folder.id}),
            return_exceptions=True,
        )
        if deleted is None:
            assert isinstance(child, FolderNotFoundError)
            assert isinstance(row, FolderNotFoundError)
        else:
            assert isinstance(deleted, FolderNotEmptyError)
            for placed, holder in ((child, "parent_id"), (row, "folder_id")):
                assert isinstance(placed, FolderNotFoundError) or getattr(placed, holder) == folder.id


async def test_an_id_that_is_no_uuid_names_no_folder(real_store):
    store, token = real_store
    with pytest.raises(FolderNotFoundError):
        await store.delete_folder(token)
    folder = await store.create_folder(f"{token}_self")
    with pytest.raises(FolderCycleError):
        await store.move_folder(folder.id, folder.id.upper())


async def test_a_rekey_and_a_delete_are_undone_with_the_callers_transaction(real_store, monkeypatch):
    store, token = real_store
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    await store.merge_meta(f"{token}_old", patch={"display_name": "Old"})
    await store.merge_meta(f"{token}_kept", patch={"display_name": "Kept"})

    async def failing_act() -> None:
        async with PostgresVersionedStore().transaction() as tx:
            await store.rename_tool(f"{token}_old", f"{token}_new", tx=tx)
            await store.delete_meta(f"{token}_kept", tx=tx)
            raise RuntimeError("the act failed")

    with pytest.raises(RuntimeError, match="the act failed"):
        await failing_act()
    assert await store.get_meta(f"{token}_new") is None
    assert (await store.get_meta(f"{token}_old")).display_name == "Old"
    assert (await store.get_meta(f"{token}_kept")).display_name == "Kept"
