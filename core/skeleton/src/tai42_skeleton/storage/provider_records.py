"""The stored files' records as objects of the storage provider, under the platform's reserved prefix.

One object per stored file, at the reserved prefix followed by the file's key, holds the file's
whole record as JSON. The records are written by one process alone — one ``tai serve`` worker
and no execution backend — so the per-key lock of that process is what serialises a key's
record writes; a second writing process would race them unseen.

The prefix is the platform's in every deployment, whichever store holds the records: no stored
file is written under it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from posixpath import commonpath
from typing import Final

from tai42_contract.storage import StoragePathConflictError

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.storage.ownership import (
    HeldStoredFileRecords,
    StoredFileOwnership,
    StoredFileRecordHomeRefusalError,
)

#: The prefix of the storage provider's keys reserved for the stored files' records.
STORED_FILE_RECORDS_PREFIX: Final = ".tai42-stored-file-records/"

_RECORD_CONTENT_TYPE: Final = "application/json"

#: How a provider refuses a key: a key it does not hold, or one in the way of a stored object.
_KEY_REFUSALS: Final = (ValueError, StoragePathConflictError)

#: The key under the prefix the home's proof writes: the prefix's own directory name, a key no stored file takes.
_HOME_PROOF_KEY: Final = f"{STORED_FILE_RECORDS_PREFIX}{STORED_FILE_RECORDS_PREFIX.rstrip('/')}"


def is_reserved_key(key: str) -> bool:
    """Whether ``key`` is the reserved prefix's directory or a key under it."""
    return key.startswith(STORED_FILE_RECORDS_PREFIX) or key == STORED_FILE_RECORDS_PREFIX.rstrip("/")


def _record_key(resource_id: str) -> str:
    return f"{STORED_FILE_RECORDS_PREFIX}{resource_id}"


def _home_refusal(held: str, refused: Exception) -> StoredFileRecordHomeRefusalError:
    """The provider's refusal to hold ``held`` under the prefix, in its words."""
    return StoredFileRecordHomeRefusalError(
        f"the stored files' records are kept in the storage provider under {STORED_FILE_RECORDS_PREFIX!r} "
        f"(no skeleton database is configured), and the provider refuses to hold {held}: {refused}"
    )


class _KeyLocks:
    """One ``asyncio.Lock`` per key while a block holds or waits for it; a key nobody holds keeps no lock."""

    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def locked(self, key: str) -> AsyncIterator[None]:
        """Hold ``key``'s lock through the block, waiting for its holder first."""
        entry = self._locks.get(key)
        lock, users = entry if entry is not None else (asyncio.Lock(), 0)
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks[key]
            if users == 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)


class _ProviderHeldRecords:
    """The records a :class:`ProviderStoredFileOwnership` block locked, and the writes it lands at its exit."""

    def __init__(self, records: dict[str, StoredFileOwnership]) -> None:
        self.records: Mapping[str, StoredFileOwnership] = records
        self.landing: dict[str, StoredFileOwnership | None] = {}

    async def remove(self, resource_ids: Collection[str]) -> None:
        """Remove the records of ``resource_ids``, landed at the block's exit."""
        for resource_id in resource_ids:
            self.landing[resource_id] = None

    async def put(self, resource_id: str, ownership: StoredFileOwnership) -> None:
        """Replace the held record of ``resource_id`` with ``ownership``; an id the block holds no record of raises."""
        if resource_id not in self.records:
            raise KeyError(f"stored file record {resource_id!r} is not held")
        self.landing[resource_id] = ownership


class ProviderStoredFileOwnership:
    """The stored files' ownership records as objects of the storage provider, under :data:`STORED_FILE_RECORDS_PREFIX`.

    A block's writes land at its clean exit, the records written one object at a time in key order
    and the removed ones deleted after; a landing that fails raises with the writes before it landed.
    """

    def __init__(self) -> None:
        """Start with no key locked or claimed."""
        self._locks = _KeyLocks()
        self._claiming: set[str] = set()

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        """The record of ``resource_id``, or ``None`` when it is no stored file."""
        try:
            raw = await require_storage_provider().load_bytes(_record_key(resource_id))
        except FileNotFoundError:
            return None
        return StoredFileOwnership.model_validate_json(raw)

    async def get_many(self, resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        """The records of those of ``resource_ids`` that are stored files, by ``resource_id``, read side by side."""
        ids = list(dict.fromkeys(resource_ids))
        found = await asyncio.gather(*(self.get(resource_id) for resource_id in ids))
        return {resource_id: record for resource_id, record in zip(ids, found, strict=True) if record is not None}

    async def read_all(self) -> list[tuple[str, StoredFileOwnership]]:
        """Every stored file's ``resource_id`` and record, in ``resource_id`` order."""
        return await self.read_under("")

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        """Every stored file whose key starts with ``prefix``: its ``resource_id`` and record, in ``resource_id`` order.

        A record removed between the listing and its read is no stored file.
        """
        resource_ids = await self.ids_starting_with([prefix])
        found = await self.get_many(resource_ids)
        return [(resource_id, found[resource_id]) for resource_id in resource_ids if resource_id in found]

    async def ids_starting_with(self, prefixes: Collection[str]) -> list[str]:
        """The ``resource_id`` of every stored file whose key starts with one of ``prefixes``, in order.

        One listing of the records under the deepest directory every one of ``prefixes`` names; no record is read.
        """
        if not prefixes:
            return []
        wanted = tuple(_record_key(prefix) for prefix in prefixes)
        directory = commonpath([key.rpartition("/")[0] for key in wanted])
        keys = sorted(key for key in await require_storage_provider().list(directory) if key.startswith(wanted))
        return [key.removeprefix(STORED_FILE_RECORDS_PREFIX) for key in keys]

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldStoredFileRecords]:
        """Lock the records of ``resource_ids`` as they stand, in key order, through the block; land its writes at exit.

        A key another block is claiming has no record yet: it is neither waited for nor held.
        """
        async with AsyncExitStack() as locks:
            locked: list[str] = []
            for resource_id in sorted(set(resource_ids)):
                if resource_id not in self._claiming:
                    await locks.enter_async_context(self._locks.locked(resource_id))
                    locked.append(resource_id)
            held = _ProviderHeldRecords(await self.get_many(locked))
            yield held
            await _land(held.landing)

    @asynccontextmanager
    async def claim_or_hold(
        self, resource_id: str, ownership: StoredFileOwnership
    ) -> AsyncIterator[HeldStoredFileRecords]:
        """Claim ``resource_id`` with ``ownership``, or lock its record where it has one; held through the block.

        The claimed record lands at the block's clean exit, after its writes; until then a hold of
        the key sees no record and does not wait, and a second claim waits.
        """
        async with self._locks.locked(resource_id):
            existing = await self.get(resource_id)
            if existing is not None:
                held = _ProviderHeldRecords({resource_id: existing})
                yield held
                await _land(held.landing)
                return
            self._claiming.add(resource_id)
            try:
                claim = _ProviderHeldRecords({})
                yield claim
                await _land({resource_id: ownership, **claim.landing})
            finally:
                self._claiming.discard(resource_id)

    async def prove_home(self) -> None:
        """Write one record's bytes under the prefix and delete them, at the key no record takes.

        The delete before the write removes a proof an interrupted start left. A provider refusing
        the key (:data:`_KEY_REFUSALS`) is :class:`StoredFileRecordHomeRefusalError` in its words; any
        other failure propagates as raised. A directory beneath the prefix the provider refuses is
        met at the landing of a record there.
        """
        provider = require_storage_provider()
        await provider.delete_objects([_HOME_PROOF_KEY])
        record = StoredFileOwnership(owner=DEPLOYMENT_PRINCIPAL).model_dump_json().encode("utf-8")
        try:
            await provider.upload_bytes(_HOME_PROOF_KEY, record, _RECORD_CONTENT_TYPE)
        except _KEY_REFUSALS as refused:
            raise _home_refusal("a record there", refused) from refused
        await provider.delete_objects([_HOME_PROOF_KEY])


async def _land(landing: Mapping[str, StoredFileOwnership | None]) -> None:
    """Write each record of ``landing`` in key order, then delete each ``None``'s in one set delete.

    A record already absent is deleted already. A record's key the provider refuses
    (:data:`_KEY_REFUSALS`) is :class:`StoredFileRecordHomeRefusalError` naming it, nothing after it landed.
    """
    provider = require_storage_provider()
    for resource_id in sorted(landing):
        record = landing[resource_id]
        if record is not None:
            key = _record_key(resource_id)
            try:
                await provider.upload_bytes(key, record.model_dump_json().encode("utf-8"), _RECORD_CONTENT_TYPE)
            except _KEY_REFUSALS as refused:
                raise _home_refusal(f"the record of {resource_id!r} at {key!r}", refused) from refused
    removed = [_record_key(resource_id) for resource_id in sorted(landing) if landing[resource_id] is None]
    if removed:
        await provider.delete_objects(removed)


__all__ = ["STORED_FILE_RECORDS_PREFIX", "ProviderStoredFileOwnership", "is_reserved_key"]
