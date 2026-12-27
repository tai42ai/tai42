"""The provider-backed records store's own exits: its objects, its reads, its landing and its locks.

The store holds one object per stored file under the reserved prefix; its contract, shared with
the skeleton database's store, is proven in ``test_stored_file_records_contract``.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from pathlib import Path

import pytest
from pydantic import ValidationError
from tai42_contract.storage import Storage, StoragePathConflictError
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, wait_reached

from tai42_skeleton.storage.ownership import StoredFileOwnership, StoredFileRecordHomeRefusalError
from tai42_skeleton.storage.provider_records import (
    STORED_FILE_RECORDS_PREFIX,
    ProviderStoredFileOwnership,
    is_reserved_key,
)
from tai42_skeleton.storage.stored_files import create_stored_file

from .._fakes.local_storage import install_local_storage, install_provider_records

ALICE = StoredFileOwnership(owner="alice")
BOB = StoredFileOwnership(owner="bob")


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Storage:
    return install_local_storage(monkeypatch, tmp_path)


async def _claimed(store: ProviderStoredFileOwnership, *keys: str) -> None:
    for key in keys:
        async with store.claim_or_hold(key, ALICE):
            pass


@pytest.mark.parametrize(
    ("key", "reserved"),
    [
        (f"{STORED_FILE_RECORDS_PREFIX}a.txt", True),
        (STORED_FILE_RECORDS_PREFIX.rstrip("/"), True),
        (f"{STORED_FILE_RECORDS_PREFIX.rstrip('/')}-x.txt", False),
        (f"d/{STORED_FILE_RECORDS_PREFIX}a.txt", False),
        ("a.txt", False),
    ],
    ids=["under", "the-directory-itself", "beside", "nested", "other"],
)
def test_a_key_is_reserved_when_it_is_the_prefix_s_directory_or_under_it(key: str, reserved: bool) -> None:
    assert is_reserved_key(key) is reserved


_NO_DIRECTORY = "a parent is missing and the store does not create directories"


def _refusal(held: str, key: str) -> str:
    return (
        f"the stored files' records are kept in the storage provider under {STORED_FILE_RECORDS_PREFIX!r} "
        f"(no skeleton database is configured), and the provider refuses to hold {held}: No directory for {key}: "
        f"{_NO_DIRECTORY}"
    )


async def test_a_claim_whose_record_the_provider_refuses_raises_the_home_s_refusal_naming_the_record_s_key(
    provider: Storage, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("STORAGE_LOCAL_CREATE_DIRS", "false")
    reset_all_settings()
    (tmp_path / STORED_FILE_RECORDS_PREFIX.rstrip("/")).mkdir()
    store = ProviderStoredFileOwnership()
    key = f"{STORED_FILE_RECORDS_PREFIX}notes/a.txt"

    with pytest.raises(StoredFileRecordHomeRefusalError) as refused:
        await _claimed(store, "notes/a.txt")

    assert str(refused.value) == _refusal(f"the record of 'notes/a.txt' at {key!r}", key)
    assert isinstance(refused.value.__cause__, ValueError)
    assert await store.get("notes/a.txt") is None


async def test_a_home_proof_the_provider_refuses_raises_the_home_s_refusal(
    provider: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STORAGE_LOCAL_CREATE_DIRS", "false")
    reset_all_settings()
    key = f"{STORED_FILE_RECORDS_PREFIX}{STORED_FILE_RECORDS_PREFIX.rstrip('/')}"

    with pytest.raises(StoredFileRecordHomeRefusalError) as refused:
        await ProviderStoredFileOwnership().prove_home()

    assert str(refused.value) == _refusal("a record there", key)


async def test_a_claim_whose_record_a_leftover_record_blocks_raises_the_home_s_refusal(provider: Storage) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "notes")

    with pytest.raises(StoredFileRecordHomeRefusalError) as refused:
        await _claimed(store, "notes/today")

    assert f"the record of 'notes/today' at '{STORED_FILE_RECORDS_PREFIX}notes/today'" in str(refused.value)
    assert isinstance(refused.value.__cause__, StoragePathConflictError)
    assert await store.get("notes/today") is None


async def test_a_create_a_leftover_record_blocks_leaves_no_object(
    provider: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = install_provider_records(monkeypatch)
    await _claimed(store, "notes")

    async def _write() -> None:
        await provider.upload("notes/today", "text")

    async def _remove() -> None:
        await provider.delete("notes/today")

    with pytest.raises(StoredFileRecordHomeRefusalError):
        await create_stored_file("notes/today", ALICE, _write, _remove, standing=nullcontext())

    assert await provider.list() == [f"{STORED_FILE_RECORDS_PREFIX}notes"]


async def test_a_home_proof_an_object_at_the_prefix_blocks_raises_the_home_s_refusal(provider: Storage) -> None:
    await provider.upload(STORED_FILE_RECORDS_PREFIX.rstrip("/"), "text")

    with pytest.raises(StoredFileRecordHomeRefusalError) as refused:
        await ProviderStoredFileOwnership().prove_home()

    assert isinstance(refused.value.__cause__, StoragePathConflictError)


async def test_a_record_is_one_object_under_the_prefix_holding_the_whole_record(provider: Storage) -> None:
    store = ProviderStoredFileOwnership()
    shared = ALICE.reshared(["bob"])
    await _claimed(store, "d/a.txt")
    async with store.held(["d/a.txt"]) as held:
        await held.put("d/a.txt", shared)

    assert await provider.list() == [f"{STORED_FILE_RECORDS_PREFIX}d/a.txt"]
    assert json.loads(await provider.load(f"{STORED_FILE_RECORDS_PREFIX}d/a.txt")) == shared.model_dump(mode="json")


async def test_a_read_under_a_prefix_that_ends_inside_a_name_answers_every_key_starting_with_it(
    provider: Storage,
) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "ab/x.txt", "a/y.txt", "a.txt", "b/z.txt")

    assert [key for key, _ in await store.read_under("a")] == ["a.txt", "a/y.txt", "ab/x.txt"]
    assert [key for key, _ in await store.read_under("a/")] == ["a/y.txt"]
    assert await store.read_under("c/") == []


class _ListsAGoneRecord(Storage):
    """``provider`` whose listing also names the record of ``gone.txt``, which no object holds."""

    def __init__(self, provider: Storage) -> None:
        self._provider = provider

    async def list(self, directory: str | None = None) -> list[str]:
        return [*await self._provider.list(directory), f"{STORED_FILE_RECORDS_PREFIX}gone.txt"]

    async def load(self, path: str) -> str:
        return await self._provider.load(path)

    async def load_bytes(self, path: str) -> bytes:
        return await self._provider.load_bytes(path)

    async def upload(self, path: str, content: str) -> None:
        await self._provider.upload(path, content)

    async def delete(self, path: str) -> None:
        await self._provider.delete(path)

    async def stat(self, path: str):  # type: ignore[no-untyped-def]
        return await self._provider.stat(path)

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        return await self._provider.load_range(path, start, length)


async def test_a_record_removed_between_the_listing_and_its_read_is_no_stored_file(
    monkeypatch: pytest.MonkeyPatch, provider: Storage
) -> None:
    from tai42_skeleton.app import instance

    store = ProviderStoredFileOwnership()
    await _claimed(store, "a.txt")
    monkeypatch.setattr(instance.app._storage_registry, "_provider", _ListsAGoneRecord(provider))

    assert await store.read_all() == [("a.txt", ALICE)]


async def test_a_record_that_does_not_read_as_a_record_raises(provider: Storage) -> None:
    store = ProviderStoredFileOwnership()
    await provider.upload(f"{STORED_FILE_RECORDS_PREFIX}a.txt", '{"owner": 7}')

    with pytest.raises(ValidationError):
        await store.get("a.txt")
    with pytest.raises(ValidationError):
        await store.read_all()


async def test_a_provider_read_failure_propagates_from_every_read(
    monkeypatch: pytest.MonkeyPatch, provider: Storage
) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "a.txt")

    async def _down(*_args: object) -> bytes:
        raise ConnectionError("the provider is down")

    monkeypatch.setattr(provider, "load_bytes", _down)
    for read in (store.get("a.txt"), store.get_many(["a.txt"]), store.read_all(), store.read_under("a")):
        with pytest.raises(ConnectionError, match="the provider is down"):
            await read


async def test_a_landing_that_fails_raises_with_the_writes_before_it_landed(
    monkeypatch: pytest.MonkeyPatch, provider: Storage
) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "a.txt", "b.txt")
    upload_bytes = provider.upload_bytes

    async def _fails_on_b(path: str, data: bytes, content_type: str | None = None) -> None:
        if path.endswith("b.txt"):
            raise ConnectionError("the write of b failed")
        await upload_bytes(path, data, content_type)

    monkeypatch.setattr(provider, "upload_bytes", _fails_on_b)
    shared = ALICE.reshared(["bob"])

    async def _reshare_both() -> None:
        async with store.held(["b.txt", "a.txt"]) as held:
            await held.put("a.txt", shared)
            await held.put("b.txt", shared)

    with pytest.raises(ConnectionError, match="the write of b failed"):
        await _reshare_both()
    assert await store.get_many(["a.txt", "b.txt"]) == {"a.txt": shared, "b.txt": ALICE}


async def test_a_claim_whose_record_fails_to_land_raises_and_leaves_the_key_free_to_hold(
    monkeypatch: pytest.MonkeyPatch, provider: Storage
) -> None:
    store = ProviderStoredFileOwnership()

    async def _down(*_args: object) -> None:
        raise ConnectionError("the record write failed")

    monkeypatch.setattr(provider, "upload_bytes", _down)
    with pytest.raises(ConnectionError, match="the record write failed"):
        await _claimed(store, "a.txt")

    assert await store.get("a.txt") is None
    async with asyncio.timeout(WAIT_TIMEOUT_S), store.held(["a.txt"]) as held:
        assert dict(held.records) == {}
    assert len(store._locks._locks) == 0


async def test_a_removal_of_a_record_already_gone_lands_as_removed(provider: Storage) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "a.txt")

    async with store.held(["a.txt", "gone.txt"]) as held:
        await held.remove(["a.txt", "gone.txt"])

    assert await provider.list() == []


async def test_a_block_s_locks_leave_the_store_whichever_way_it_ends(provider: Storage) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "a.txt")

    async def _raising() -> None:
        async with store.held(["a.txt", "a.txt", "b.txt"]):
            raise ConnectionError("the block failed")

    with pytest.raises(ConnectionError):
        await _raising()
    entered = asyncio.Event()

    async def _parked() -> None:
        async with store.held(["a.txt"]):
            entered.set()
            await asyncio.Event().wait()

    parked = asyncio.create_task(_parked())
    await wait_reached(entered, "the block's entry")
    waiting = asyncio.create_task(_raising())
    await asyncio.sleep(0)
    assert len(store._locks._locks) == 1
    parked.cancel()
    waiting.cancel()
    await asyncio.gather(parked, waiting, return_exceptions=True)

    assert len(store._locks._locks) == 0


async def test_a_key_naming_a_directory_of_records_has_no_record_of_its_own(provider: Storage) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "d/a.txt")

    assert await store.get("d") is None
    async with store.held(["d"]) as held:
        assert dict(held.records) == {}


async def test_a_key_under_a_stored_file_s_key_has_no_record(provider: Storage) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "a.txt")

    assert await store.get("a.txt/x") is None
    async with store.held(["a.txt/x"]) as held:
        assert dict(held.records) == {}


@pytest.mark.parametrize("end", ["raises", "cancelled"])
async def test_a_claim_whose_block_raises_or_is_cancelled_lands_nothing_and_frees_the_key(
    provider: Storage, end: str
) -> None:
    store = ProviderStoredFileOwnership()
    entered, fail = asyncio.Event(), asyncio.Event()
    claiming_at_exit: list[set[str]] = []

    async def _first() -> None:
        try:
            async with store.claim_or_hold("a.txt", ALICE):
                entered.set()
                await park_until(fail)
                raise ConnectionError("the object write failed")
        finally:
            # Read in the step the block ends in: the waiting claim may take the key at its next step.
            claiming_at_exit.append(set(store._claiming))

    async def _second() -> dict[str, StoredFileOwnership]:
        async with store.claim_or_hold("a.txt", BOB) as claim:
            return dict(claim.records)

    first = asyncio.create_task(_first())
    await wait_reached(entered, "the first claim's block")
    second = asyncio.create_task(_second())
    await asyncio.sleep(0)
    assert not second.done()
    if end == "cancelled":
        first.cancel()
    else:
        fail.set()
    with pytest.raises(asyncio.CancelledError if end == "cancelled" else ConnectionError):
        await first

    assert claiming_at_exit == [set()]
    assert await asyncio.wait_for(second, WAIT_TIMEOUT_S) == {}
    assert await store.get("a.txt") == BOB
    assert store._claiming == set()
    assert len(store._locks._locks) == 0


@pytest.mark.parametrize("raises", [False, True], ids=["clean-exit", "raising-exit"])
async def test_a_claim_that_finds_a_record_holds_it_and_lands_its_put_at_a_clean_exit_alone(
    provider: Storage, raises: bool
) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "a.txt")

    async def _hold() -> None:
        async with store.claim_or_hold("a.txt", BOB) as held:
            assert dict(held.records) == {"a.txt": ALICE}
            await held.put("a.txt", BOB)
            if raises:
                raise ConnectionError("the object write failed")

    if raises:
        with pytest.raises(ConnectionError, match="the object write failed"):
            await _hold()
    else:
        await _hold()
    assert await store.get("a.txt") == (ALICE if raises else BOB)
    assert store._claiming == set()
    assert len(store._locks._locks) == 0


async def test_a_provider_listing_failure_propagates_from_every_listing_read(
    monkeypatch: pytest.MonkeyPatch, provider: Storage
) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "a.txt")

    async def _down(*_args: object) -> list[str]:
        raise ConnectionError("the provider is down")

    monkeypatch.setattr(provider, "list", _down)
    for read in (store.read_all(), store.read_under("a")):
        with pytest.raises(ConnectionError, match="the provider is down"):
            await read


async def test_a_removal_whose_delete_fails_partway_raises_with_the_records_before_it_removed(
    monkeypatch: pytest.MonkeyPatch, provider: Storage
) -> None:
    store = ProviderStoredFileOwnership()
    await _claimed(store, "d/a.txt", "d/b.txt", "d/c.txt")
    delete = provider.delete

    async def _fails_on_b(path: str) -> None:
        if path.endswith("b.txt"):
            raise ConnectionError("the delete of b failed")
        await delete(path)

    monkeypatch.setattr(provider, "delete", _fails_on_b)

    async def _remove_all() -> None:
        async with store.held(["d/a.txt", "d/b.txt", "d/c.txt"]) as held:
            await held.remove(["d/a.txt", "d/b.txt", "d/c.txt"])

    with pytest.raises(ConnectionError, match="the delete of b failed"):
        await _remove_all()
    assert sorted(await store.get_many(["d/a.txt", "d/b.txt", "d/c.txt"])) == ["d/b.txt", "d/c.txt"]
    assert len(store._locks._locks) == 0
