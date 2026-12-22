"""In-memory stored-file ownership records for the storage and template doors' tests.

:class:`MemoryStoredFileOwnership` holds the records a test writes: :meth:`MemoryStoredFileOwnership.own`
writes a stored file's record alone. A test stages a stored file by writing its object and its record
(``stage_stored_file``), or takes every object a provider holds as a stored file
(:func:`install_held_stored_files`).

A hold or a claim locks its keys, so a hold or a claim of a locked key waits, as the store's rows
make it wait, and lands its writes at its exit. A hold of a key under an unlanded claim waits here
too, where the store sees no row to lock: coarser, and no act does it. A fake staging another
request's act lands it outside every hold's own read: before a step's lock or after a block ends.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Collection, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Literal, cast

import pytest
from tai42_contract.storage import Storage

from tai42_skeleton.storage import ownership as ownership_module
from tai42_skeleton.storage.ownership import (
    HeldStoredFileRecords,
    PostgresStoredFileOwnership,
    StoredFileOwnership,
    StoredFileOwnershipStore,
    StoredFileRecordHomeRefusalError,
)

from .memory_storage import InMemoryBytesStorage
from .ownership_check import set_ownership_gate


class MemoryStoredFileOwnership:
    """The stored files' ownership records, in memory."""

    def __init__(self) -> None:
        self.records: dict[str, StoredFileOwnership] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # How many holds and claims wait for each key's lock now.
        self.waiting: Counter[str] = Counter()

    def own(self, resource_id: str, owner: str = "deployment", **fields: Any) -> StoredFileOwnership:
        """Record ``resource_id`` as ``owner``'s stored file, with ``fields`` over the created defaults."""
        record = StoredFileOwnership(owner=owner, **fields)
        self.records[resource_id] = record
        return record

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        return self.records.get(resource_id)

    async def get_many(self, resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        found = {resource_id: await self.get(resource_id) for resource_id in resource_ids}
        return {resource_id: record for resource_id, record in found.items() if record is not None}

    async def read_all(self) -> list[tuple[str, StoredFileOwnership]]:
        return await self._every_record()

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        return [
            (resource_id, record)
            for resource_id, record in await self._every_record()
            if resource_id.startswith(prefix)
        ]

    async def _every_record(self) -> list[tuple[str, StoredFileOwnership]]:
        return sorted(self.records.items())

    @asynccontextmanager
    async def _locked(self, resource_ids: Collection[str]) -> AsyncIterator[None]:
        acquired: list[asyncio.Lock] = []
        try:
            for resource_id in sorted(set(resource_ids)):
                lock = self._locks[resource_id]
                self.waiting[resource_id] += 1
                try:
                    await lock.acquire()
                finally:
                    self.waiting[resource_id] -= 1
                acquired.append(lock)
            yield
        finally:
            for lock in reversed(acquired):
                lock.release()

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldMemoryRecords]:
        """The records of ``resource_ids`` as :meth:`get` reads them once locked; the block's writes land at exit."""
        async with self._locked(resource_ids):
            current = {resource_id: await self.get(resource_id) for resource_id in resource_ids}
            held = HeldMemoryRecords(
                {resource_id: record for resource_id, record in current.items() if record is not None}
            )
            yield held
            self._land(held)

    @asynccontextmanager
    async def claim_or_hold(self, resource_id: str, ownership: StoredFileOwnership) -> AsyncIterator[HeldMemoryRecords]:
        """``resource_id`` locked: claimed where :meth:`get` reads no record, else its record held.

        At a clean exit the claim's record lands where the key had none, the block's writes where it
        had one; a block that raises lands nothing.
        """
        async with self._locked([resource_id]):
            existing = await self.get(resource_id)
            held = HeldMemoryRecords({} if existing is None else {resource_id: existing})
            yield held
            if existing is None:
                self.records[resource_id] = ownership
                return
            self._land(held)

    async def prove_home(self) -> None:
        """Nothing to prove: memory holds every record."""

    def _land(self, held: HeldMemoryRecords) -> None:
        for resource_id in held.removed:
            self.records.pop(resource_id, None)
        self.records.update(held.written)


class HeldMemoryRecords:
    """The records a :meth:`MemoryStoredFileOwnership.held` or ``claim_or_hold`` block holds; the writes it made."""

    def __init__(self, records: dict[str, StoredFileOwnership]) -> None:
        self.records: Mapping[str, StoredFileOwnership] = records
        self.removed: list[str] = []
        self.written: dict[str, StoredFileOwnership] = {}

    async def remove(self, resource_ids: Collection[str]) -> None:
        self.removed.extend(resource_ids)

    async def put(self, resource_id: str, ownership: StoredFileOwnership) -> None:
        if resource_id not in self.records:
            raise KeyError(f"stored file record {resource_id!r} is not held")
        self.written[resource_id] = ownership


class FailingClaimOrHoldLandings(MemoryStoredFileOwnership):
    """The records, whose ``claim_or_hold`` of the keys ``fails`` names fails to land after its block, landing nothing.

    ``claim`` names a key with no record, ``hold`` a key with one; every other ``claim_or_hold``,
    and every hold, is the memory store's. The landing raises :meth:`landing_error`.
    """

    LANDING_ERROR = "the records connection was lost at the claim's commit"

    def __init__(self, fails: Literal["claim", "hold"]) -> None:
        super().__init__()
        self._fails = fails

    def landing_error(self) -> Exception:
        """A lost connection: a landing whose outcome is unknown."""
        return ConnectionError(self.LANDING_ERROR)

    @asynccontextmanager
    async def claim_or_hold(self, resource_id: str, ownership: StoredFileOwnership) -> AsyncIterator[HeldMemoryRecords]:
        async with super().claim_or_hold(resource_id, ownership) as claim:
            yield claim
            if (resource_id in claim.records) == (self._fails == "hold"):
                raise self.landing_error()


class HomeRefusedClaimLandings(FailingClaimOrHoldLandings):
    """The records, whose home refuses the landing of a claimed key's record, landing nothing."""

    HOME_REFUSAL = "the records' home refuses the record's key"

    def __init__(self) -> None:
        super().__init__("claim")

    def landing_error(self) -> Exception:
        """The home's refusal: the store wrote nothing."""
        return StoredFileRecordHomeRefusalError(self.HOME_REFUSAL)


class StoredFilesStorage(InMemoryBytesStorage):
    """A bytes store that stages an object as a stored file of the deployment, with its record.

    A delete of the object deletes its record with it, as the storage door does.
    """

    def __init__(self, records: MemoryStoredFileOwnership) -> None:
        super().__init__()
        self.records = records

    def stage_stored_file(self, path: str, data: bytes, content_type: str | None = None) -> None:
        """Stage ``data`` at ``path`` with ``content_type``, and the deployment's record of it."""
        self.put(path, data, content_type)
        self.records.own(path)

    async def delete(self, path: str) -> None:
        await super().delete(path)
        self.records.records.pop(path, None)


def records_of(resource_ids: Iterable[str], owner: str = "deployment") -> MemoryStoredFileOwnership:
    """Records staging each of ``resource_ids`` as ``owner``'s stored file, private."""
    records = MemoryStoredFileOwnership()
    for resource_id in resource_ids:
        records.own(resource_id, owner)
    return records


def install_stored_file_ownership[S: MemoryStoredFileOwnership | PostgresStoredFileOwnership | FailingHolds](
    monkeypatch: pytest.MonkeyPatch, store: S
) -> S:
    """Make ``store`` the stored files' ownership store, chosen as the skeleton database's.

    A stored file needs a storage provider: where the app registers none, an in-memory one is
    registered beside the store.
    """
    from tai42_skeleton.app import instance

    chosen = ownership_module._Choice(cast("StoredFileOwnershipStore", store))
    monkeypatch.setattr(ownership_module, "_choice", chosen)
    if instance.app.storage.provider is None:
        monkeypatch.setattr(instance.app._storage_registry, "_provider", InMemoryBytesStorage())
    return store


def install_over_staged_records[S: MemoryStoredFileOwnership](
    monkeypatch: pytest.MonkeyPatch, store: S, staged: MemoryStoredFileOwnership
) -> S:
    """Make ``store`` the stored files' ownership store, holding the records a test staged on ``staged``."""
    install_stored_file_ownership(monkeypatch, store)
    store.records.update(staged.records)
    return store


def recorded_holds(monkeypatch: pytest.MonkeyPatch, files: StoredFileOwnershipStore) -> list[list[str]]:
    """The ids of each hold ``files`` is asked for from now on, sorted, one entry per hold."""
    holds: list[list[str]] = []
    held = files.held

    def recording(resource_ids: Collection[str]) -> Any:
        holds.append(sorted(resource_ids))
        return held(resource_ids)

    monkeypatch.setattr(files, "held", recording)
    return holds


class FailingHolds:
    """``store``'s records, whose hold fails on entry (``enter``) or at its exit after the block (``exit``).

    A hold failing at its exit has landed its writes first; every other read and claim is ``store``'s.
    """

    ENTRY_ERROR = "the records store is down"
    EXIT_ERROR = "the records connection was lost at its commit"

    def __init__(self, store: StoredFileOwnershipStore, fail: Literal["enter", "exit"]) -> None:
        self._store = store
        self._fail = fail

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        return await self._store.get(resource_id)

    async def get_many(self, resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        return await self._store.get_many(resource_ids)

    async def read_all(self) -> list[tuple[str, StoredFileOwnership]]:
        return await self._store.read_all()

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        return await self._store.read_under(prefix)

    def claim_or_hold(
        self, resource_id: str, ownership: StoredFileOwnership
    ) -> AbstractAsyncContextManager[HeldStoredFileRecords]:
        return self._store.claim_or_hold(resource_id, ownership)

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldStoredFileRecords]:
        if self._fail == "enter":
            raise ConnectionError(self.ENTRY_ERROR)
        async with self._store.held(resource_ids) as held:
            yield held
        raise ConnectionError(self.EXIT_ERROR)

    async def prove_home(self) -> None:
        await self._store.prove_home()


class HeldStoredFiles(MemoryStoredFileOwnership):
    """Every object ``provider`` holds is a stored file of ``owner``, private, unless a record a test wrote differs."""

    def __init__(self, provider: Storage, owner: str = "deployment") -> None:
        super().__init__()
        self._provider = provider
        self._owner = owner

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        if resource_id in self.records:
            return self.records[resource_id]
        try:
            await self._provider.stat(resource_id)
        except FileNotFoundError:
            return None
        return StoredFileOwnership(owner=self._owner)

    async def _every_record(self) -> list[tuple[str, StoredFileOwnership]]:
        held = {resource_id: StoredFileOwnership(owner=self._owner) for resource_id in await self._provider.list()}
        return sorted({**held, **self.records}.items())


def install_held_stored_files(
    monkeypatch: pytest.MonkeyPatch, provider: Storage, owner: str = "deployment"
) -> HeldStoredFiles:
    """Make ``provider`` the app's storage provider and every object it holds a stored file of ``owner``.

    The ownership rule is the one access control off has (the deployment's own principal owns every
    record), so any run may use what the provider holds and nothing else.
    """
    from tai42_skeleton.app import instance

    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    set_ownership_gate(monkeypatch, enable=False)
    return install_stored_file_ownership(monkeypatch, HeldStoredFiles(provider, owner))


def stage_another_makers_private_file(
    monkeypatch: pytest.MonkeyPatch, resource_id: str, maker: str = "x"
) -> MemoryStoredFileOwnership:
    """Stage ``resource_id`` as ``maker``'s private stored file, the ownership rule as access control on has it.

    A run acting as any other principal cannot use it; answers the records that hold it.
    """
    set_ownership_gate(monkeypatch, enable=True)
    records = install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    records.own(resource_id, maker)
    return records
