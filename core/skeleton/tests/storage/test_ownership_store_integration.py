"""The ownership records on a real Postgres: the stored files' rows and a versioned document's column.

OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres; the baseline migration is applied first.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.clients import client_ctx
from tai42_kit.db import apply_migrations
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.db import skeleton_entry
from tai42_skeleton.storage.ownership import PostgresStoredFileOwnership, StoredFileOwnership
from tai42_skeleton.versioning.store import PostgresVersionedStore

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"
# Long enough that a lock wait is told apart from scheduling noise.
HOLD_SECONDS = 0.5


@pytest.fixture
async def token(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres ownership records are opt-in: set {_OPT_IN_ENV}=1 and the TAI_DATABASE_DEFAULT_PG_*"
        )
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    yield uuid.uuid4().hex[:12]
    await release_loop_bound_resources()


async def _claimed(store: PostgresStoredFileOwnership, key: str, record: StoredFileOwnership) -> None:
    async with store.claim_or_hold(key, record) as claim:
        assert not claim.records


async def _removed(store: PostgresStoredFileOwnership, *keys: str) -> None:
    async with store.held(keys) as held:
        await held.remove(keys)


async def test_a_stored_file_s_record_is_claimed_replaced_listed_and_removed(token: str) -> None:
    store = PostgresStoredFileOwnership()
    first, second = f"{token}/a.txt", f"{token}/b.txt"
    owned = StoredFileOwnership(owner="alice")
    await _claimed(store, first, owned)
    await _claimed(store, second, StoredFileOwnership(owner="bob"))
    assert await store.get(first) == owned

    shared = owned.model_copy(update={"visibility": "shared", "shared_with": ["bob"]})
    async with store.held([first]) as held:
        assert held.records == {first: owned}
        await held.put(first, shared)
    assert await store.get(first) == shared
    assert [(key, record.owner) for key, record in await store.read_all() if key.startswith(token)] == [
        (first, "alice"),
        (second, "bob"),
    ]

    await _removed(store, first, second)
    assert await store.get(first) is None
    assert [key for key, _ in await store.read_all() if key.startswith(token)] == []


@pytest.mark.parametrize(
    ("directory", "under", "beside"),
    [
        ("d_r", ["d_r/a.txt", "d_r/b/c.txt"], ["dxr/a.txt", "d_r-x.txt", "d_r"]),
        ("p%", ["p%/a.txt"], ["pz/a.txt", "p%z/a.txt"]),
        ("b\\", ["b\\/a.txt"], ["b/a.txt", "bz/a.txt"]),
    ],
    ids=["underscore", "percent", "backslash"],
)
async def test_a_read_under_a_prefix_answers_the_records_whose_key_starts_with_it_and_no_other(
    token: str, directory: str, under: list[str], beside: list[str]
) -> None:
    store = PostgresStoredFileOwnership()
    for key in [*under, *beside]:
        await _claimed(store, f"{token}/{key}", StoredFileOwnership(owner="alice"))

    read = await store.read_under(f"{token}/{directory}/")

    wanted = {f"{token}/{key}" for key in under}
    assert {key for key, _ in read} == wanted
    assert read == [(key, record) for key, record in await store.read_all() if key in wanted]


async def test_a_stored_file_s_record_is_claimed_once_and_a_second_claim_writes_nothing(token: str) -> None:
    store = PostgresStoredFileOwnership()
    key = f"{token}/a.txt"
    first = StoredFileOwnership(owner="alice")
    try:
        await _claimed(store, key, first)
        async with store.claim_or_hold(key, StoredFileOwnership(owner="bob")) as claim:
            assert claim.records == {key: first}
        assert await store.get(key) == first
    finally:
        await _removed(store, key)


async def test_a_held_block_lands_its_remove_and_put_at_its_exit_and_another_connection_reads_them_unchanged_inside(
    token: str,
) -> None:
    store = PostgresStoredFileOwnership()
    removed, replaced = f"{token}/a.txt", f"{token}/b.txt"
    transferred = StoredFileOwnership(owner="bob", transferred_by="alice", transferred_at=datetime.now(UTC))
    await _claimed(store, removed, StoredFileOwnership(owner="alice"))
    await _claimed(store, replaced, transferred)
    reshared = transferred.reshared(["carol"])

    async with store.held([replaced, removed]) as held:
        assert held.records == {removed: StoredFileOwnership(owner="alice"), replaced: transferred}
        await held.remove([removed])
        await held.put(replaced, reshared)
        assert await store.get(removed) == StoredFileOwnership(owner="alice")
        assert await store.get(replaced) == transferred

    assert await store.get(removed) is None
    assert await store.get(replaced) == reshared
    await _removed(store, replaced)


async def test_a_held_block_that_raises_lands_nothing(token: str) -> None:
    store = PostgresStoredFileOwnership()
    key = f"{token}/a.txt"
    record = StoredFileOwnership(owner="alice")
    await _claimed(store, key, record)

    async def _remove_failing() -> None:
        async with store.held([key]) as held:
            await held.remove([key])
            raise ConnectionError("the block failed")

    with pytest.raises(ConnectionError, match="the block failed"):
        await _remove_failing()

    assert await store.get(key) == record
    await _removed(store, key)


async def _waits_for(
    blocker: Callable[[asyncio.Event, asyncio.Event], Coroutine[Any, Any, None]], waiter: Awaitable[Any]
) -> Any:
    """Run ``blocker`` to its hold (``entered``), prove ``waiter`` waits on it, then release it; answer the waiter."""
    entered, release = asyncio.Event(), asyncio.Event()
    holding = asyncio.create_task(blocker(entered, release))
    await asyncio.wait_for(entered.wait(), HOLD_SECONDS * 10)
    waiting = asyncio.ensure_future(waiter)
    try:
        await asyncio.sleep(HOLD_SECONDS)
        assert not waiting.done()
    finally:
        release.set()
    await asyncio.gather(holding, return_exceptions=True)
    return await waiting


@pytest.mark.parametrize("lands", [True, False], ids=["removal-lands", "removal-rolls-back"])
async def test_a_claim_of_a_key_under_a_held_removal_waits_for_it_to_end(token: str, lands: bool) -> None:
    store = PostgresStoredFileOwnership()
    key = f"{token}/a.txt"
    alice, bob = StoredFileOwnership(owner="alice"), StoredFileOwnership(owner="bob")
    await _claimed(store, key, alice)

    async def _remove(entered: asyncio.Event, release: asyncio.Event) -> None:
        async with store.held([key]) as held:
            await held.remove([key])
            entered.set()
            await release.wait()
            if not lands:
                raise ConnectionError("the block failed")

    async def _claim() -> bool:
        async with store.claim_or_hold(key, bob) as claim:
            return key not in claim.records

    assert await _waits_for(_remove, _claim()) is lands
    assert await store.get(key) == (bob if lands else alice)
    await _removed(store, key)


@pytest.mark.parametrize("lands", [True, False], ids=["first-lands", "first-rolls-back"])
async def test_a_second_claim_of_a_key_waits_for_the_first_to_end(token: str, lands: bool) -> None:
    store = PostgresStoredFileOwnership()
    key = f"{token}/a.txt"
    alice, bob = StoredFileOwnership(owner="alice"), StoredFileOwnership(owner="bob")

    async def _first(entered: asyncio.Event, release: asyncio.Event) -> None:
        async with store.claim_or_hold(key, alice) as claim:
            assert not claim.records
            entered.set()
            await release.wait()
            if not lands:
                raise ConnectionError("the block failed")

    async def _second() -> bool:
        async with store.claim_or_hold(key, bob) as claim:
            return key not in claim.records

    assert await _waits_for(_first, _second()) is not lands
    assert await store.get(key) == (alice if lands else bob)
    await _removed(store, key)


async def test_a_held_block_of_a_key_another_holds_waits_for_it(token: str) -> None:
    store = PostgresStoredFileOwnership()
    key = f"{token}/a.txt"
    alice = StoredFileOwnership(owner="alice")
    await _claimed(store, key, alice)
    reshared = alice.reshared(["bob"])

    async def _first(entered: asyncio.Event, release: asyncio.Event) -> None:
        async with store.held([key]) as held:
            await held.put(key, reshared)
            entered.set()
            await release.wait()

    async def _second() -> StoredFileOwnership | None:
        async with store.held([key]) as held:
            return held.records.get(key)

    assert await _waits_for(_first, _second()) == reshared
    await _removed(store, key)


async def test_a_claim_of_a_key_another_holds_waits_for_the_hold_and_then_holds_its_record(token: str) -> None:
    store = PostgresStoredFileOwnership()
    key = f"{token}/a.txt"
    alice = StoredFileOwnership(owner="alice")
    await _claimed(store, key, alice)
    reshared = alice.reshared(["bob"])

    async def _hold(entered: asyncio.Event, release: asyncio.Event) -> None:
        async with store.held([key]) as held:
            await held.put(key, reshared)
            entered.set()
            await release.wait()

    async def _claim() -> dict[str, StoredFileOwnership]:
        async with store.claim_or_hold(key, StoredFileOwnership(owner="bob")) as claim:
            return dict(claim.records)

    assert await _waits_for(_hold, _claim()) == {key: reshared}
    assert await store.get(key) == reshared
    await _removed(store, key)


@pytest.mark.parametrize("waiter", ["held", "delete"])
async def test_a_hold_of_a_key_a_claim_locked_waits_for_the_claim_to_end(token: str, waiter: str) -> None:
    store = PostgresStoredFileOwnership()
    key = f"{token}/a.txt"
    alice = StoredFileOwnership(owner="alice")
    await _claimed(store, key, alice)

    async def _claim(entered: asyncio.Event, release: asyncio.Event) -> None:
        async with store.claim_or_hold(key, StoredFileOwnership(owner="bob")) as claim:
            assert claim.records == {key: alice}
            entered.set()
            await release.wait()

    async def _hold() -> StoredFileOwnership | None:
        async with store.held([key]) as held:
            if waiter == "delete":
                await held.remove([key])
            return held.records.get(key)

    assert await _waits_for(_claim, _hold()) == alice
    assert await store.get(key) == (None if waiter == "delete" else alice)
    if waiter == "held":
        await _removed(store, key)


async def test_a_claim_of_an_existing_key_lands_the_handle_s_put_at_its_exit(token: str) -> None:
    store = PostgresStoredFileOwnership()
    key = f"{token}/a.txt"
    alice, bob = StoredFileOwnership(owner="alice"), StoredFileOwnership(owner="bob")
    await _claimed(store, key, alice)

    async with store.claim_or_hold(key, bob) as claim:
        assert claim.records == {key: alice}
        await claim.put(key, bob)
        assert await store.get(key) == alice

    assert await store.get(key) == bob
    await _removed(store, key)


async def test_a_versioned_document_s_ownership_column_is_written_and_read_back(token: str) -> None:
    store = PostgresVersionedStore()
    kind = f"owned-{token}"
    ownership = {"owner": "alice", "visibility": "private", "shared_with": None, "enabled": True}
    try:
        created = await store.create(kind, "p", {"n": 1}, ownership=ownership)
        assert created.ownership == ownership
        assert (await store.get(kind, "p")).ownership == ownership
        shared = {**ownership, "visibility": "shared", "shared_with": "*"}
        await store.set_ownership(kind, "p", shared)
        assert [record.ownership for record in await store.list(kind)] == [shared]
        await store.save_version(kind, "p", {"n": 2})
        assert (await store.rollback(kind, "p", 1)).ownership == shared
        assert (await store.rename(kind, "p", "q")).ownership == shared
        with pytest.raises(DocumentNotFoundError):
            await store.set_ownership(kind, "absent", shared)
        await store.create(kind, "bare", {"n": 1})
        assert (await store.get(kind, "bare")).ownership is None
    finally:
        await store.delete(kind, "q")
        await store.delete(kind, "bare")
