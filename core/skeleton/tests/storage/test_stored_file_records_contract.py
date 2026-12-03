"""The stored files' records store's contract, held by both stores: the skeleton database's and the provider's.

The provider-backed store runs offline over a local-filesystem provider on a temporary root. The
Postgres store is OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*``
at a live Postgres; the baseline migration is applied first.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tai42_kit.db import apply_migrations
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.db import skeleton_entry
from tai42_skeleton.storage.ownership import (
    PostgresStoredFileOwnership,
    StoredFileOwnership,
    StoredFileOwnershipStore,
)
from tai42_skeleton.storage.provider_records import ProviderStoredFileOwnership

from .._fakes.local_storage import install_local_storage

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"
# Long enough that a lock wait is told apart from scheduling noise.
HOLD_SECONDS = 0.5

#: One store of the records under test, and the token its test's keys start with.
type Records = tuple[StoredFileOwnershipStore, str]


@pytest.fixture(params=[pytest.param("postgres", marks=pytest.mark.integration), "provider"])
async def records(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[Records]:
    """One store of the stored files' records, and a token naming this test's keys apart from any other's."""
    token = uuid.uuid4().hex[:12]
    if request.param == "provider":
        install_local_storage(monkeypatch, tmp_path)
        yield ProviderStoredFileOwnership(), token
        return
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres ownership records are opt-in: set {_OPT_IN_ENV}=1 and the TAI_DATABASE_DEFAULT_PG_*"
        )
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    yield PostgresStoredFileOwnership(), token
    await release_loop_bound_resources()


async def _claimed(store: StoredFileOwnershipStore, key: str, record: StoredFileOwnership) -> None:
    async with store.claim_or_hold(key, record) as claim:
        assert not claim.records


async def _removed(store: StoredFileOwnershipStore, *keys: str) -> None:
    async with store.held(keys) as held:
        await held.remove(keys)


async def test_a_stored_file_s_record_is_claimed_replaced_listed_and_removed(records: Records) -> None:
    store, token = records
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
    records: Records, directory: str, under: list[str], beside: list[str]
) -> None:
    store, token = records
    if isinstance(store, ProviderStoredFileOwnership):
        # A provider's one id space holds no key beside a key under it.
        beside = [key for key in beside if not any(other.startswith(f"{key}/") for other in under)]
    for key in [*under, *beside]:
        await _claimed(store, f"{token}/{key}", StoredFileOwnership(owner="alice"))

    read = await store.read_under(f"{token}/{directory}/")

    wanted = {f"{token}/{key}" for key in under}
    assert {key for key, _ in read} == wanted
    assert read == [(key, record) for key, record in await store.read_all() if key in wanted]


async def test_a_stored_file_s_record_is_claimed_once_and_a_second_claim_writes_nothing(records: Records) -> None:
    store, token = records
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
    records: Records,
) -> None:
    store, token = records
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


async def test_a_held_block_that_raises_lands_nothing(records: Records) -> None:
    store, token = records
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
async def test_a_claim_of_a_key_under_a_held_removal_waits_for_it_to_end(records: Records, lands: bool) -> None:
    store, token = records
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
async def test_a_second_claim_of_a_key_waits_for_the_first_to_end(records: Records, lands: bool) -> None:
    store, token = records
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


async def test_a_held_block_of_a_key_another_holds_waits_for_it(records: Records) -> None:
    store, token = records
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


async def test_a_claim_of_a_key_another_holds_waits_for_the_hold_and_then_holds_its_record(records: Records) -> None:
    store, token = records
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
async def test_a_hold_of_a_key_a_claim_locked_waits_for_the_claim_to_end(records: Records, waiter: str) -> None:
    store, token = records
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


async def test_a_claim_of_an_existing_key_lands_the_handle_s_put_at_its_exit(records: Records) -> None:
    store, token = records
    key = f"{token}/a.txt"
    alice, bob = StoredFileOwnership(owner="alice"), StoredFileOwnership(owner="bob")
    await _claimed(store, key, alice)

    async with store.claim_or_hold(key, bob) as claim:
        assert claim.records == {key: alice}
        await claim.put(key, bob)
        assert await store.get(key) == alice

    assert await store.get(key) == bob
    await _removed(store, key)


async def test_a_hold_of_a_key_a_claim_is_claiming_sees_no_record_and_does_not_wait(
    records: Records,
) -> None:
    store, token = records
    key = f"{token}/a.txt"
    alice = StoredFileOwnership(owner="alice")
    claimed, release = asyncio.Event(), asyncio.Event()

    async def _claim() -> None:
        async with store.claim_or_hold(key, alice) as claim:
            assert not claim.records
            claimed.set()
            await release.wait()

    claiming = asyncio.create_task(_claim())
    await asyncio.wait_for(claimed.wait(), HOLD_SECONDS * 10)
    try:
        async with asyncio.timeout(HOLD_SECONDS * 10), store.held([key]) as held:
            assert dict(held.records) == {}
    finally:
        release.set()
        await claiming
    assert await store.get(key) == alice
    await _removed(store, key)


async def test_a_held_block_s_put_of_a_key_it_holds_no_record_of_raises(
    records: Records,
) -> None:
    store, token = records
    key = f"{token}/a.txt"

    async def _put_unheld() -> None:
        async with store.held([key]) as held:
            await held.put(key, StoredFileOwnership(owner="alice"))

    with pytest.raises(KeyError, match="is not held"):
        await _put_unheld()
    assert await store.get(key) is None


async def test_a_claim_whose_block_raises_lands_no_record(records: Records) -> None:
    store, token = records
    key = f"{token}/a.txt"

    async def _failing_claim() -> None:
        async with store.claim_or_hold(key, StoredFileOwnership(owner="alice")):
            raise ConnectionError("the object write failed")

    with pytest.raises(ConnectionError, match="the object write failed"):
        await _failing_claim()
    assert await store.get(key) is None


async def test_a_read_of_many_answers_the_stored_files_among_them_alone(
    records: Records,
) -> None:
    store, token = records
    first, absent = f"{token}/a.txt", f"{token}/none.txt"
    alice = StoredFileOwnership(owner="alice")
    await _claimed(store, first, alice)

    assert await store.get_many([first, absent]) == {first: alice}
    assert await store.get_many([]) == {}
    await _removed(store, first)
