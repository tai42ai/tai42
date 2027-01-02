"""The stored file's acts, the one sequence each door of the kind calls: write, delete, list and use.

A stored file is an object a principal added through the storage or the template door, named by
its key, with one ownership record; the records alone say which objects are stored files. Each
act takes the record's half here and the object's half from the door, which keeps its own
eviction and broadcast.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, nullcontext
from typing import Final

from tai42_contract.errors import OperationError
from tai42_contract.ownership import HeldNameGoneError, OwnershipAct, RecordOutOfReachError
from tai42_contract.storage import StoragePathConflictError, directory_prefix
from tai42_contract.template import TemplateNotFoundError
from tai42_kit.ownership import held_name_gone, records_to_remove
from tai42_kit.utils.error_text import error_text
from tai42_kit.utils.uncancellable_wait import finish_after_failure, finish_through_cancellation

from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.ownership.check import check_act, check_principal_act, records_in_reach
from tai42_skeleton.ownership.owner_write import owners_upsert
from tai42_skeleton.ownership.standing import owned_writes
from tai42_skeleton.ownership.transfer_settle import settle_transfers_on
from tai42_skeleton.storage.configuration_hold import refuse_held_edit, refuse_held_lowering
from tai42_skeleton.storage.own_door_places import PLATFORM_PLACES
from tai42_skeleton.storage.ownership import (
    FILE_KIND,
    HeldStoredFileRecords,
    StoredFileOwnership,
    StoredFileRecordHomeRefusalError,
    file_in_reach,
    reached_file,
    stored_file_ownership,
)
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX, is_reserved_key
from tai42_skeleton.template.stored_uses import TextHolder


class StoredFileClaimedError(FileExistsError):
    """A create found ``resource_id`` already a stored file: another write claimed its record first.

    ``record`` is that record as the claim locked it.
    """

    def __init__(self, resource_id: str, record: StoredFileOwnership) -> None:
        """Name ``resource_id`` and keep its ``record`` as the claim found it."""
        self.record = record
        super().__init__(resource_id)


class StoredFileRecordLandingError(Exception):
    """The landing of a create's claimed record raised once its object was written; the object was removed.

    The record may or may not stand; one that stands is a stored file with no object, which its
    owner uploads again or deletes.
    """

    def __init__(self, resource_id: str, fault: BaseException) -> None:
        """Name the stored key ``resource_id`` and the landing's ``fault``."""
        self.resource_id = resource_id
        super().__init__(
            f"the landing of the record of {resource_id} raised, so it may or may not stand; its object was "
            f"removed: {error_text(fault)}"
        )


class StoredFileRecordsRemovalError(Exception):
    """A delete removed its objects but the removal of their records raised.

    Each record may or may not stand; one that stands keeps its file a stored file to the doors.
    """

    def __init__(self, resource_ids: Sequence[str], fault: BaseException) -> None:
        """Name the deleted files ``resource_ids`` and the removal's ``fault``."""
        self.resource_ids = list(resource_ids)
        super().__init__(
            f"deleted {', '.join(resource_ids)}; the removal of their records raised, so each may or may not "
            f"stand: {error_text(fault)}"
        )


_TEXT_ONLY_REFUSAL = "the storage provider holds text only and cannot store this object"


class _ObjectWriteBrokenOffError(Exception):
    """A claimed key's object write ended with no answer whether the object stands; ``fault`` is what ended it."""

    def __init__(self, fault: BaseException) -> None:
        self.fault = fault
        super().__init__(repr(fault))


#: The longest a create whose object write broke off waits for its record to land.
_BROKEN_OFF_LANDING_SECONDS: Final = 10.0


async def path_conflict_refusal(act: str, resource_id: str, exc: StoragePathConflictError) -> ConflictError:
    """The doors' ``409`` for a write of ``resource_id`` the store's shape refuses.

    The ids in the way may sit beneath ``resource_id`` or above it as a file, so the text names
    them without placing them. It names those the acting principal reads, and says of the others
    only that they are there.
    """
    records = await stored_file_ownership().get_many(exc.conflicts)
    keyed = [(conflict, records[conflict]) for conflict in exc.conflicts if conflict in records]
    readable = [conflict for conflict, _ in await records_in_reach(keyed)]
    head = f"cannot {act} {resource_id!r}: it collides with stored objects"
    if not readable:
        return ConflictError(f"{head} outside your reach")
    named = StoragePathConflictError(resource_id, readable).conflicts_summary()
    if len(readable) < len(exc.conflicts):
        return ConflictError(f"{head}: {named}, and others outside your reach")
    return ConflictError(f"{head}: {named}; delete them first")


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

    The places are the records' reserved prefix and :data:`PLATFORM_PLACES`: no stored file is written under any.
    """
    if is_reserved_key(resource_id):
        raise BadRequestError(f"key {resource_id} is under the platform's reserved prefix {STORED_FILE_RECORDS_PREFIX}")
    for place in PLATFORM_PLACES:
        if place.holds(resource_id):
            raise BadRequestError(place.refusal(resource_id))


async def _claimed_write[T](resource_id: str, write_object: Callable[[], Awaitable[T]]) -> T:
    """The claimed key's object write; an object that is no stored file at the key is a ``409``, nothing written.

    A refusal of the write stored nothing and is raised as it is. Any other end of it, a
    cancellation among them, does not say whether the object stands or still will: it is
    :class:`_ObjectWriteBrokenOffError`.
    """
    if await _holds_object(resource_id):
        raise ConflictError(f"cannot store {resource_id!r}: an object that is no stored file holds that key")
    try:
        async with store_refusal_as_bad_request():
            return await write_object()
    except (OperationError, StoragePathConflictError):
        raise
    except (Exception, asyncio.CancelledError) as exc:
        raise _ObjectWriteBrokenOffError(exc) from None


@asynccontextmanager
async def _claimed_or_held(
    resource_id: str, ownership: StoredFileOwnership, remove_object: Callable[[], Awaitable[None]]
) -> AsyncIterator[HeldStoredFileRecords]:
    """The store's ``claim_or_hold`` of ``resource_id``, a claim landing at the block's clean exit.

    The landing runs to its end through a cancellation of the caller. A block that ends without
    raising on a key it claimed has written the key's object; a landing that raises then removes it
    by ``remove_object``, the door's undo of what its ``write_object`` wrote. A record the home
    refuses raises the refusal, nothing stored; a landing that raises otherwise is
    :class:`StoredFileRecordLandingError`.

    A block whose object write broke off lands the claim too, then raises what ended the write: the
    object may stand, or still come to, and only a record lets the owner write the key again or
    delete it.
    """
    broken_off: BaseException | None = None
    async with AsyncExitStack() as holding:
        claim = await holding.enter_async_context(stored_file_ownership().claim_or_hold(resource_id, ownership))
        try:
            yield claim
        except _ObjectWriteBrokenOffError as exc:
            broken_off = exc.fault
        created = resource_id not in claim.records

        async def land() -> None:
            try:
                await holding.aclose()
            except Exception as exc:
                if created:
                    await remove_object()
                if created and not isinstance(exc, StoredFileRecordHomeRefusalError):
                    raise StoredFileRecordLandingError(resource_id, exc) from exc
                raise

        what = f"the landing of the record of {resource_id}"
        if broken_off is None:
            await finish_through_cancellation(land(), what=what)
        else:
            await finish_after_failure(land(), broken_off, timeout_seconds=_BROKEN_OFF_LANDING_SECONDS, what=what)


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
    writing nothing; a create whose object write is refused leaves no record; one whose object write
    breaks off raises what ended it and leaves the record, a stored file its owner writes again or
    deletes; a second create of the key waits for the first to land, then raises
    :class:`StoredFileClaimedError` with the first's record; a record whose landing raises after the
    object's write is :class:`StoredFileRecordLandingError`, the object removed.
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
    write (an object that is no stored file at it is a ``409``, nothing written; an object write that
    breaks off leaves the record; a record whose landing raises after the object's write is
    :class:`StoredFileRecordLandingError`, the object removed); a stored file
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
    async with owners_upsert(FILE_KIND, resource_id, read=lambda: stored_file_ownership().get(resource_id)) as decided:
        existing = decided.record
        if existing is None:
            ownership = StoredFileOwnership(owner=decided.owner)
            try:
                return await create_stored_file(
                    resource_id, ownership, write_object, remove_object, standing=nullcontext()
                )
            except StoredFileClaimedError as exc:
                existing = exc.record
                await check_act(existing, OwnershipAct.EDIT, name=resource_id)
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
    """The records' removal as read, held through the objects' delete and landed after it.

    The records are held by the store's own locks, their owners' standing read under a share of the
    guard, and each transfer of one that landed before this delete marked so, before the body; with
    access control off no standing is read and no transfer marked. No record lock is taken: the store's
    lock keeps a rewrite from landing meanwhile, and one advisory lock per file would bound a
    directory's delete by the server's lock table.
    A record that is not as read when the records are locked — gone, or changed since — refuses
    the delete before the body with a ``409`` naming it, nothing deleted; a body that raises leaves
    the records; a removal whose landing raises is :class:`StoredFileRecordsRemovalError`, the
    records as the failure left them.
    """
    resource_ids = [resource_id for resource_id, _ in files]
    async with owned_writes(FILE_KIND, {record.owner for _, record in files}) as share:
        objects_deleted = False
        try:
            async with stored_file_ownership().held(resource_ids) as held:
                _as_read(held, files, "delete")
                if share is not None:
                    await settle_transfers_on(share.connection, FILE_KIND.key, resource_ids, held.records)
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

    ``delete_object`` is handed the record's hold to enter first: the record locked by its store, its
    owner's standing read and a transfer of it that landed marked so. The store's held check runs
    inside it, on the record as locked, then the object's delete; the record goes with the object.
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
    directory holding none of them is ``404 directory '<directory>' holds no file of yours or does
    not exist``, the same words whether or not it holds others' files; a file under it the
    principal may not delete is left out. A directory the store refuses — the root or above it,
    or one that is no store key — is a ``400`` in the store's words, nothing read.
    """
    deletable: list[tuple[str, StoredFileOwnership]] = []
    async with store_refusal_as_bad_request():
        prefix = directory_prefix(directory)
    for resource_id, record in await stored_file_ownership().read_under(prefix):
        try:
            await check_act(record, OwnershipAct.DELETE, name=resource_id)
        except RecordOutOfReachError:
            continue
        deletable.append((resource_id, record))
    if not deletable:
        raise NotFoundError(f"directory {directory!r} holds no file of yours or does not exist")
    return deletable


async def delete_stored_files[T](
    files: Sequence[tuple[str, StoredFileOwnership]],
    delete_objects: Callable[[AbstractAsyncContextManager[None]], Awaitable[T]],
) -> T:
    """Delete the stored files ``files``, each its owner's act on its listed record: their objects, then their records.

    ``delete_objects`` is handed one hold of every record to enter first, as
    :func:`delete_stored_file`'s is; the store's held check runs inside it, on the records as locked,
    then the objects' delete; the records go with them. Answers the objects' delete.
    Reads no record again: each record is held as read when the delete locks it; one that is not
    as read — gone, or changed since — refuses the whole delete with a ``409`` naming it, nothing
    deleted.
    """
    return await delete_objects(_owned_removal(files))


async def remove_owners_files(
    owner: str, names: Sequence[str], remove_objects: Callable[[list[str]], Awaitable[None]]
) -> list[str]:
    """Remove each stored file of ``names`` that is ``owner``'s, its account ending; answer the keys gone.

    Their objects go, then their records. No standing is asked and no holder refuses: whatever names a
    removed file fails from then on. The records are held through ``remove_objects``; one that is
    another's when they are locked is left as it is. A failure of ``remove_objects`` leaves every
    record, so the removal runs again.
    """
    async with stored_file_ownership().held(names) as held:
        leaving = records_to_remove(owner, names, held.records.items())
        removed = sorted(resource_id for resource_id, record in leaving.items() if record is not None)
        if removed:
            await held.remove(removed)
            await remove_objects(removed)
    return list(leaving)


async def stored_files_in_reach() -> list[tuple[str, StoredFileOwnership]]:
    """Every stored file the acting principal reads in a list, with its record, in key order."""
    return await records_in_reach(await stored_file_ownership().read_all())


class StoredFileUses:
    """The acting principal's uses of stored files as sources, each checked on its record as one read fetched it.

    :meth:`read` fetches the records of the keys it has not read yet in one round trip;
    :meth:`check` checks a key on its record, reading a key not read yet alone first;
    :meth:`check_held` checks one a stored text names as that text's owner, each pair of them once.
    The text a render starts from, or the source read, is ``holder``'s, or, with none, the acting principal's.
    """

    def __init__(self, holder: TextHolder | None = None) -> None:
        """Start with no record read."""
        self._holder = holder
        self._records: dict[str, StoredFileOwnership | None] = {}
        self._held_passed: set[tuple[str, str]] = set()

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

    async def check_held(self, resource_id: str, holder_id: str | None) -> None:
        """Assert the owner of the stored text ``holder_id`` may use the stored file ``resource_id`` it names.

        ``None`` is the text the render starts from, or the record that holds the source read. Refuses
        as :meth:`check` does; a key that is no stored file is
        :class:`~tai42_contract.ownership.HeldNameGoneError`. A ``holder_id`` with no
        record is a text not stored yet: its names are the acting principal's.
        """
        owner = await self._owner_of(holder_id, resource_id)
        if owner is None:
            await self.check(resource_id)
            return
        await self.read((resource_id,))
        record = self._records[resource_id]
        if record is None:
            raise HeldNameGoneError(held_name_gone(FILE_KIND.noun.one, resource_id))
        asked = (owner, resource_id)
        if asked in self._held_passed:
            return
        try:
            await check_principal_act(owner, record, OwnershipAct.USE, name=resource_id)
        except RecordOutOfReachError as exc:
            raise FileNotFoundError(resource_id) from exc
        self._held_passed.add(asked)

    async def _owner_of(self, text_id: str | None, resource_id: str) -> str | None:
        """The owner of the text ``text_id``, its record read with that of ``resource_id``, which it names."""
        if text_id is None:
            return None if self._holder is None else await self._holder()
        await self.read((resource_id, text_id))
        text = self._records[text_id]
        return None if text is None else text.owner


async def check_stored_file_use(resource_id: str) -> None:
    """Assert the acting principal may use the stored file ``resource_id`` as a source, on its record read now.

    Refuses as :meth:`StoredFileUses.check` does.
    """
    await StoredFileUses().check(resource_id)


async def template_ownership(template_id: str) -> StoredFileOwnership:
    """The record of the stored file ``template_id`` as it stands, asked of nobody's reach.

    A key that is no stored file raises ``TemplateNotFoundError`` in a held name's words.
    """
    record = await stored_file_ownership().get(template_id)
    if record is None:
        raise TemplateNotFoundError(held_name_gone(FILE_KIND.noun.one, template_id))
    return record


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
    "remove_owners_files",
    "replace_stored_file_record",
    "store_refusal_as_bad_request",
    "stored_files_in_reach",
    "stored_files_under",
    "template_ownership",
    "write_stored_file",
]
