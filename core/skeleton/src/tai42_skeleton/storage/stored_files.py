"""The stored file's acts, the one sequence each door of the kind calls: write, delete, list and use.

A stored file is an object a principal added through the storage or the template door, named by
its key, with one ownership record; the records alone say which objects are stored files. Each
act takes the record's half here and the object's half from the door, which keeps its own
eviction and broadcast.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext

from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.storage import StoragePathConflictError, directory_prefix

from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.ownership import check_act, owned_writes, owners_upsert, records_in_reach
from tai42_skeleton.storage.configuration_hold import refuse_held_edit, refuse_held_lowering
from tai42_skeleton.storage.ownership import (
    FILE_FEATURE,
    FILE_KIND,
    HeldStoredFileRecords,
    StoredFileOwnership,
    StoredFileRecordHomeRefusalError,
    file_in_reach,
    reached_file,
    stored_file_ownership,
)
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX, is_reserved_key


class StoredFileClaimedError(FileExistsError):
    """A create found ``resource_id`` already a stored file: another write claimed its record first.

    ``record`` is that record as the claim locked it.
    """

    def __init__(self, resource_id: str, record: StoredFileOwnership) -> None:
        """Name ``resource_id`` and keep its ``record`` as the claim found it."""
        self.record = record
        super().__init__(resource_id)


class StoredFileRecordLandingError(Exception):
    """A create wrote its object but the landing of its claimed record raised.

    The record may or may not stand; where it does not, the key holds an object that is no stored
    file to the doors.
    """

    def __init__(self, resource_id: str, fault: BaseException) -> None:
        """Name the stored key ``resource_id`` and the landing's ``fault``."""
        self.resource_id = resource_id
        super().__init__(f"stored {resource_id}; the landing of its record raised, so it may or may not stand: {fault}")


class StoredFileRecordsRemovalError(Exception):
    """A delete removed its objects but the removal of their records raised.

    Each record may or may not stand; one that stands keeps its file a stored file to the doors.
    """

    def __init__(self, resource_ids: Sequence[str], fault: BaseException) -> None:
        """Name the deleted files ``resource_ids`` and the removal's ``fault``."""
        self.resource_ids = list(resource_ids)
        super().__init__(
            f"deleted {', '.join(resource_ids)}; the removal of their records raised, so each may or may not "
            f"stand: {fault}"
        )


_TEXT_ONLY_REFUSAL = "the storage provider holds text only and cannot store this object"


def path_conflict_refusal(act: str, resource_id: str, exc: StoragePathConflictError) -> ConflictError:
    """The doors' ``409`` for a write of ``resource_id`` the store's shape refuses.

    The ids in the way may sit beneath ``resource_id`` or above it as a file, so the text names
    them without placing them.
    """
    return ConflictError(
        f"cannot {act} {resource_id!r}: it collides with stored objects: {exc.conflicts_summary()}; delete them first"
    )


@asynccontextmanager
async def store_refusal_as_bad_request() -> AsyncIterator[None]:
    """Raise the store's refusal of a key, a directory or content, a ``ValueError``, as the doors' ``400`` in its words.

    A text-only store's refusal of bytes is the codec's ``UnicodeDecodeError``, whose words say
    nothing to a caller: it is the ``400`` naming the store text-only.
    """
    try:
        yield
    except UnicodeDecodeError as exc:
        raise BadRequestError(_TEXT_ONLY_REFUSAL) from exc
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc


async def _holds_object(resource_id: str) -> bool:
    try:
        async with store_refusal_as_bad_request():
            await require_storage_provider().stat(resource_id)
    except FileNotFoundError:
        return False
    return True


def _refuse_platform_place(resource_id: str) -> None:
    """Refuse with a ``400`` a stored file's write naming a key on or under a place of the platform's own objects.

    The places are the records' reserved prefix and the jq library's place: no stored file is written under either.
    """
    # The jq library's package reaches the worker bus, whose start imports this module.
    from tai42_skeleton.jq_library.places import LIBRARY_DIR_ID

    if is_reserved_key(resource_id):
        raise BadRequestError(f"key {resource_id} is under the platform's reserved prefix {STORED_FILE_RECORDS_PREFIX}")
    if resource_id == LIBRARY_DIR_ID or resource_id.startswith(directory_prefix(LIBRARY_DIR_ID)):
        raise BadRequestError(
            f"'{resource_id}' is under the jq library's place '{LIBRARY_DIR_ID}', which is written only through "
            "PUT /api/jq-library/files, PUT /api/state-templates/{name} and DELETE /api/state-templates/{name}"
        )


async def _claimed_write[T](resource_id: str, write_object: Callable[[], Awaitable[T]]) -> T:
    """The claimed key's object write; an object that is no stored file at the key is a ``409``, nothing written."""
    if await _holds_object(resource_id):
        raise ConflictError(f"cannot store {resource_id!r}: an object that is no stored file holds that key")
    async with store_refusal_as_bad_request():
        return await write_object()


@asynccontextmanager
async def _claimed_or_held(
    resource_id: str, ownership: StoredFileOwnership, remove_object: Callable[[], Awaitable[None]]
) -> AsyncIterator[HeldStoredFileRecords]:
    """The store's ``claim_or_hold`` of ``resource_id``, a claim landing at the block's clean exit.

    A block that ends without raising on a key it claimed has written the key's object. A landing
    the records' home refuses wrote no record: the object is removed by ``remove_object``, the
    door's removal through the store's delete seam of what its ``write_object`` wrote, and the
    refusal raised, nothing stored. A landing that raises otherwise is
    :class:`StoredFileRecordLandingError`, the object left as written.
    """
    object_written = False
    try:
        async with stored_file_ownership().claim_or_hold(resource_id, ownership) as claim:
            yield claim
            object_written = resource_id not in claim.records
    except StoredFileRecordHomeRefusalError:
        if object_written:
            await remove_object()
        raise
    except Exception as exc:
        if not object_written:
            raise
        raise StoredFileRecordLandingError(resource_id, exc) from exc


async def create_stored_file[T](
    resource_id: str,
    ownership: StoredFileOwnership,
    write_object: Callable[[], Awaitable[T]],
    remove_object: Callable[[], Awaitable[None]],
    *,
    standing: AbstractAsyncContextManager[object],
) -> T:
    """Create the stored file ``resource_id``: claim its record, held through its key's check and write; land both.

    Answers the object's write. A key that is a stored file raises :class:`StoredFileClaimedError`
    with its record, writing nothing; a key holding an object that is no stored file is a ``409``,
    writing nothing; a create whose object write fails leaves no record; a second create of the key
    waits for the first to land, then raises :class:`StoredFileClaimedError` with the first's record;
    a record whose landing raises after the object's write is :class:`StoredFileRecordLandingError`.
    ``standing`` is entered before the claim and held through it and the object's write. A key
    on or under a platform place (:func:`_refuse_platform_place`) is a ``400``, nothing entered; a key or content the
    provider refuses is a ``400`` in the provider's words, writing nothing and leaving no record.
    A record's key the provider refuses is a ``500``, the object removed, nothing stored, the
    refusal in the log.
    """
    _refuse_platform_place(resource_id)
    async with standing, _claimed_or_held(resource_id, ownership, remove_object) as claim:
        existing = claim.records.get(resource_id)
        if existing is not None:
            raise StoredFileClaimedError(resource_id, existing)
        return await _claimed_write(resource_id, write_object)


async def put_stored_file(
    resource_id: str,
    ownership: StoredFileOwnership,
    write_object: Callable[[], Awaitable[None]],
    remove_object: Callable[[], Awaitable[None]],
) -> bool:
    """Write ``resource_id`` as the stored file ``ownership`` says, whether or not it is one; answer whether one stood.

    A key with no record is the create, its claim held through its key's check and its object's
    write (an object that is no stored file at it is a ``409``, nothing written; a record whose
    landing raises after the object's write is :class:`StoredFileRecordLandingError`); a stored file
    takes the object, then the record, while its record is held, a ``409`` writing nothing where
    that would leave a file a configuration holds not shared with ``*``. Runs under no standing:
    the administrator's act. A key on or under a platform place is a ``400``, nothing written;
    a key or content the provider refuses is a ``400`` in the provider's words, the record as it was.
    A record's key the provider refuses is a ``500``, the object removed, nothing stored, the
    refusal in the log.
    """
    _refuse_platform_place(resource_id)
    async with _claimed_or_held(resource_id, ownership, remove_object) as claim:
        if resource_id not in claim.records:
            await _claimed_write(resource_id, write_object)
            return False
        await refuse_held_lowering(resource_id, claim.records[resource_id], ownership)
        async with store_refusal_as_bad_request():
            await write_object()
        await claim.put(resource_id, ownership)
        return True


async def _edit_stored_file[T](
    resource_id: str, existing: StoredFileOwnership, write_object: Callable[[], Awaitable[T]]
) -> T:
    """The owner's edit of the stored file ``resource_id``: its object written while its record is held as read.

    Its record is left as it is; a record not as read — gone, or changed since — is a ``409``,
    nothing written, as is a file a configuration holds; a key or content the provider refuses is a
    ``400`` in the provider's words, the record as it is.
    """
    async with stored_file_ownership().held([resource_id]) as held:
        _as_read(held, [(resource_id, existing)], "store")
        await refuse_held_edit(resource_id, existing)
        async with store_refusal_as_bad_request():
            return await write_object()


async def write_stored_file[T](
    resource_id: str, write_object: Callable[[], Awaitable[T]], remove_object: Callable[[], Awaitable[None]]
) -> T:
    """Write the stored file ``resource_id``: a create owned by the acting principal and private, or its owner's edit.

    The record is read, decided and written under its lock
    (:func:`~tai42_skeleton.ownership.owner_write.owners_upsert`), its owner's standing held. A key
    that holds an object that is no stored file is refused; a record a write that takes no lock
    landed after the read makes the write its owner's edit. A key on or under a platform place is a
    ``400``, nothing held. Answers the object's write.
    """
    _refuse_platform_place(resource_id)
    async with owners_upsert(
        FILE_KIND, resource_id, feature=FILE_FEATURE, read=lambda: stored_file_ownership().get(resource_id)
    ) as decided:
        existing = decided.record
        if existing is None:
            ownership = StoredFileOwnership(owner=decided.owner)
            try:
                return await create_stored_file(
                    resource_id, ownership, write_object, remove_object, standing=nullcontext()
                )
            except StoredFileClaimedError as exc:
                existing = exc.record
                await check_act(existing, OwnershipAct.EDIT, name=resource_id, feature=FILE_FEATURE)
        return await _edit_stored_file(resource_id, existing, write_object)


def _as_read(held: HeldStoredFileRecords, files: Sequence[tuple[str, StoredFileOwnership]], act: str) -> None:
    """Refuse ``act`` with a ``409`` where a record of ``files`` is not as it was read: gone, or changed since."""
    changed = [resource_id for resource_id, record in files if held.records.get(resource_id) != record]
    if changed:
        raise ConflictError(
            f"cannot {act} {', '.join(repr(resource_id) for resource_id in changed)}: "
            "the stored file changed since it was read"
        )


async def replace_stored_file_record(
    resource_id: str, as_read: StoredFileOwnership, updated: StoredFileOwnership, *, act: str
) -> None:
    """Replace the record of the stored file ``resource_id`` with ``updated``, held as read (``as_read``).

    A record not as read — gone, or changed since — refuses ``act`` with a ``409``, nothing written;
    so does an ``updated`` that leaves a file a configuration holds not shared with ``*``.
    """
    async with stored_file_ownership().held([resource_id]) as held:
        _as_read(held, [(resource_id, as_read)], act)
        await refuse_held_lowering(resource_id, as_read, updated)
        await held.put(resource_id, updated)


@asynccontextmanager
async def _owned_removal(files: Sequence[tuple[str, StoredFileOwnership]]) -> AsyncIterator[None]:
    """The owners' standing and the records' removal as read, held through the objects' delete and landed after it.

    A record that is not as read when the records are locked — gone, or changed since — refuses
    the delete before the body with a ``409`` naming it, nothing deleted; a body that raises leaves
    the records; a removal whose landing raises is :class:`StoredFileRecordsRemovalError`, the
    records as the failure left them.
    """
    resource_ids = [resource_id for resource_id, _ in files]
    async with owned_writes(FILE_KIND, {record.owner for _, record in files}):
        objects_deleted = False
        try:
            async with stored_file_ownership().held(resource_ids) as held:
                _as_read(held, files, "delete")
                await held.remove(resource_ids)
                yield
                objects_deleted = True
        except Exception as exc:
            if not objects_deleted:
                raise
            raise StoredFileRecordsRemovalError(resource_ids, exc) from exc


async def delete_stored_file[T](
    resource_id: str, delete_object: Callable[[AbstractAsyncContextManager[None]], Awaitable[T]]
) -> T:
    """Delete the stored file ``resource_id``, its owner's act: its object, then its record; answer the object's delete.

    ``delete_object`` is handed the owner's standing to enter first; the store's held check runs
    inside it, on the records as locked, then the object's delete; the record goes with the object.
    ``delete_object`` answers an object already absent as deleted: the record is the file's
    existence to the doors. A key
    with no record is out of reach; a record that is not as read when the delete locks it —
    gone, or changed since — refuses the delete with a ``409`` naming it, nothing deleted.
    """
    ownership = await reached_file(resource_id, OwnershipAct.DELETE)
    return await delete_object(_owned_removal([(resource_id, ownership)]))


async def stored_files_under(directory: str) -> list[tuple[str, StoredFileOwnership]]:
    """The acting principal's stored files under ``directory``, each its own to delete, with its record, in key order.

    Each record is the one this listing read; the delete acts on it and reads none again. A
    directory holding none of them is ``404 directory '<directory>' not found``; a file under it
    the principal may not delete is left out. A directory the store refuses — the root or above it,
    or one that is no store key — is a ``400`` in the store's words, nothing read.
    """
    deletable: list[tuple[str, StoredFileOwnership]] = []
    async with store_refusal_as_bad_request():
        prefix = directory_prefix(directory)
    for resource_id, record in await stored_file_ownership().read_under(prefix):
        try:
            await check_act(record, OwnershipAct.DELETE, name=resource_id, feature=FILE_FEATURE)
        except RecordOutOfReachError:
            continue
        deletable.append((resource_id, record))
    if not deletable:
        raise NotFoundError(f"directory {directory!r} not found")
    return deletable


async def delete_stored_files[T](
    files: Sequence[tuple[str, StoredFileOwnership]],
    delete_objects: Callable[[AbstractAsyncContextManager[None]], Awaitable[T]],
) -> T:
    """Delete the stored files ``files``, each its owner's act on its listed record: their objects, then their records.

    ``delete_objects`` is handed one standing of every owner to enter first; the store's held
    check runs inside it, on the records as locked, then the objects' delete; the records go with
    them. Answers the objects' delete.
    Reads no record again: each record is held as read when the delete locks it; one that is not
    as read — gone, or changed since — refuses the whole delete with a ``409`` naming it, nothing
    deleted.
    """
    return await delete_objects(_owned_removal(files))


async def stored_files_in_reach() -> list[tuple[str, StoredFileOwnership]]:
    """Every stored file the acting principal reads in a list, with its record, in key order."""
    return await records_in_reach(await stored_file_ownership().read_all(), feature=FILE_FEATURE)


class StoredFileUses:
    """The acting principal's uses of stored files as sources, each checked on its record as one read fetched it.

    :meth:`read` fetches the records of the keys it has not read yet in one round trip;
    :meth:`check` checks a key on its record, reading a key not read yet alone first.
    """

    def __init__(self) -> None:
        """Start with no record read."""
        self._records: dict[str, StoredFileOwnership | None] = {}

    async def read(self, resource_ids: Collection[str]) -> None:
        """Fetch, in one round trip, the records of those of ``resource_ids`` not read yet; none left reads nothing."""
        unread = sorted({resource_id for resource_id in resource_ids if resource_id not in self._records})
        if not unread:
            return
        found = await stored_file_ownership().get_many(unread)
        for resource_id in unread:
            self._records[resource_id] = found.get(resource_id)

    async def check(self, resource_id: str) -> None:
        """Assert the acting principal may use the stored file ``resource_id`` as a source.

        A key that is no stored file in the principal's reach raises ``FileNotFoundError``, the
        answer a key the store does not hold gets; a disabled file raises its refusal.
        """
        if resource_id not in self._records:
            await self.read((resource_id,))
        try:
            await file_in_reach(resource_id, self._records[resource_id], OwnershipAct.USE)
        except RecordOutOfReachError as exc:
            raise FileNotFoundError(resource_id) from exc


async def check_stored_file_use(resource_id: str) -> None:
    """Assert the acting principal may use the stored file ``resource_id`` as a source, on its record read now.

    Refuses as :meth:`StoredFileUses.check` does.
    """
    await StoredFileUses().check(resource_id)


__all__ = [
    "StoredFileClaimedError",
    "StoredFileRecordLandingError",
    "StoredFileRecordsRemovalError",
    "StoredFileUses",
    "check_stored_file_use",
    "create_stored_file",
    "delete_stored_file",
    "delete_stored_files",
    "path_conflict_refusal",
    "put_stored_file",
    "replace_stored_file_record",
    "store_refusal_as_bad_request",
    "stored_files_in_reach",
    "stored_files_under",
    "write_stored_file",
]
