"""The one checked write of the stored jq library: every door that changes a file under it writes through here.

A write runs, one writer at a time across the fleet (the bus lock named :data:`LIBRARY_LOCK_NAME`), against the
files stored when it starts: its changes are computed from a fresh listing, the library they make is built and
verified as one, every registered jq library referee is asked whether a stored jq program breaks against that
library, and every file it removes is checked deletable. Only then does the caller's block run, with that library
pinned as the current one, and :meth:`LibraryWrite.commit` stores the changes under one fleet eviction of the whole
library place. :func:`library_changes` answers the changes a write would make, :func:`library_texts_after` the
files' texts they leave and :func:`library_after` the library those texts make, writing nothing, for a check that
judges on the library a write is about to make.

Lock order: the library lock (fleet, ``bus.exclusive("jq-library")``) is outer and the states attachments lock is
inner; the set door and the backup library section take only the outer one; no code path takes the attachments
lock and then the library lock. The library's proof lock (fleet, ``bus.exclusive("jq-library:proof")``) is taken
inside the library lock while the candidate is proved, and is released before the attachments lock is taken.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from typing import Final

from tai42_contract.app import tai42_app
from tai42_kit.template.path_guard import UnsafeTemplatePathError, safe_template_path
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, pinned

from tai42_skeleton.app.bus import FleetResult
from tai42_skeleton.app.bus.ops import EvictTemplate
from tai42_skeleton.jq_library.holder import library_candidate, library_texts
from tai42_skeleton.jq_library.places import JQ_FILE_SUFFIX, LIBRARY_DIR_ID, template_file_id
from tai42_skeleton.jq_library.reads import stored_ids, stored_text
from tai42_skeleton.template.errors import NoStorageProviderError
from tai42_skeleton.template.resource_manager import ResourceManager

__all__ = [
    "LIBRARY_LOCK_NAME",
    "JqLibraryChanges",
    "LibraryWrite",
    "checked_library_files",
    "checked_library_write",
    "library_after",
    "library_changes",
    "library_texts_after",
    "template_library_file",
]

JqLibraryChanges = Mapping[str, str | None]
"""File changes under :data:`LIBRARY_DIR_ID`: each file id to its new text, ``None`` = the file removed."""

LIBRARY_LOCK_NAME: Final = LIBRARY_DIR_ID
"""The fleet lock every library write holds."""


@dataclass(frozen=True)
class LibraryWrite:
    """One checked library write, ready to store."""

    manager: ResourceManager
    changes: JqLibraryChanges
    """What :meth:`commit` applies; a change that leaves a stored text as it is is not in it."""

    async def commit(self, *, on_stored: Callable[[str], None] | None = None) -> FleetResult | None:
        """Store :attr:`changes` under one fleet eviction of the library place; ``None`` when there is none.

        Every process stores them, a forked job child as well. Deletes run first: a new file's id may name a
        directory where a removed file stands. A failure of a delete or a store, a removed file a stored object came
        to hold included, still publishes the eviction, then raises
        :class:`~tai42_skeleton.operations._broadcast.FleetBroadcastError` from it. ``on_stored`` is told each file id
        as its text is stored, so a caller knows what stands after such a failure.
        """
        from tai42_skeleton.operations._broadcast import broadcast_after_change

        if not self.changes:
            return None
        removed = sorted(file_id for file_id, text in self.changes.items() if text is None)
        written = sorted((file_id, text) for file_id, text in self.changes.items() if text is not None)

        async def write() -> None:
            for file_id in removed:
                await self.manager.delete_template(file_id, standing=nullcontext())
            for file_id, text in written:
                await self.manager.upload_template(file_id, text)
                if on_stored is not None:
                    on_stored(file_id)

        _, report = await broadcast_after_change(
            EvictTemplate(op="evict_template", path=LIBRARY_DIR_ID, prefix=True),
            write,
            publish_on_failure=(Exception,),
        )
        return FleetResult.model_validate(report)


@asynccontextmanager
async def checked_library_write(
    changes: Callable[[frozenset[str]], JqLibraryChanges],
) -> AsyncIterator[LibraryWrite]:
    """Hold the library lock and yield the checked write of the changes ``changes`` makes of the stored ids.

    ``changes`` is called with every id stored under :data:`LIBRARY_DIR_ID` once the lock is held; every file it
    names, one named with its stored text included, is what the referees are asked about. The candidate is the
    library as the acting principal renders the files. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` when the library the changes make refuses, when a file
    does not render for the acting principal (naming it), or naming
    every stored jq program a referee reports broken against it; a file to remove that a stored object holds raises
    the template layer's :class:`~tai42_skeleton.template.errors.StoredObjectHeldError` (or
    :class:`~tai42_skeleton.template.errors.HolderUnreadableError`). The candidate stays pinned as the current library
    for the caller's block, and the lock is held until the block ends. Changes that leave every stored file as it is
    build and check nothing and yield a write of nothing; the lock is still held for the caller's block, so a document
    the block writes never interleaves with a library write's referees. With no storage provider there is no stored
    library: a change that stores a text raises
    :class:`~tai42_skeleton.template.errors.NoStorageProviderError`, and any other yields a write of nothing.

    The candidate is proved under the library's proof lock, taken inside the library lock and released before the
    referees run; a proof that ran out of budget raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryProofTimeoutError` and nothing is stored.
    """
    from tai42_skeleton.app import instance

    manager = tai42_app.storage.resource_manager
    async with instance.app.bus.exclusive(LIBRARY_LOCK_NAME):
        if not manager.has_provider:
            _refuse_texts_without_store(changes(frozenset()))
            yield LibraryWrite(manager, {})
            return
        stored = await stored_ids(manager, LIBRARY_DIR_ID)
        named = changes(stored)
        applied = await _changed(manager, stored, named)
        if not applied:
            yield LibraryWrite(manager, {})
            return
        candidate = await library_candidate(manager, await library_texts(manager, applied), instance.app.bus)
        with pinned(candidate):
            broken = await instance.app.jq_library_referee_reports(named)
            if broken:
                raise JqLibraryError("the jq library this write makes breaks stored jq programs: " + "; ".join(broken))
            await manager.refuse_held_objects(sorted(file_id for file_id, text in applied.items() if text is None))
            yield LibraryWrite(manager, applied)


async def library_changes(changes: Callable[[frozenset[str]], JqLibraryChanges]) -> JqLibraryChanges:
    """The changes ``changes`` makes of the ids stored under :data:`LIBRARY_DIR_ID`; nothing stored.

    With no storage provider it is called with no id, and a change that stores a text raises
    :class:`~tai42_skeleton.template.errors.NoStorageProviderError`.
    """
    manager = tai42_app.storage.resource_manager
    if not manager.has_provider:
        named = changes(frozenset())
        _refuse_texts_without_store(named)
        return named
    return changes(await stored_ids(manager, LIBRARY_DIR_ID))


async def library_texts_after(changes: JqLibraryChanges) -> dict[str, str]:
    """The authored texts, by file id, of the files ``changes`` of the stored ids (:func:`library_changes`) leave.

    Read as :func:`checked_library_write` reads them for the same changes; ``{}`` with no storage provider. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` when a file the library is built from is not a ``.jq``
    file, not stored or not UTF-8 text.
    """
    manager = tai42_app.storage.resource_manager
    if not manager.has_provider:
        return {}
    return await library_texts(manager, changes)


async def library_after(texts: Mapping[str, str], *, standing_in: Mapping[str, str] | None = None) -> JqLibrary:
    """The verified library the library files' authored ``texts`` (:func:`library_texts_after`) make; nothing stored.

    The library :func:`checked_library_write` pins for the same texts, built without its lock and without asking
    its referees, and nothing read from the store but what the files render; given ``standing_in``, each of its texts
    is read in place of the stored text at its id as the files render. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` when that library refuses; with no storage provider it
    is the empty library.
    """
    from tai42_skeleton.app import instance

    manager = tai42_app.storage.resource_manager
    if not manager.has_provider:
        return NO_LIBRARY
    return await library_candidate(manager, texts, instance.app.bus, standing_in=standing_in)


def _refuse_texts_without_store(changes: JqLibraryChanges) -> None:
    """Raise :class:`NoStorageProviderError` when ``changes`` stores a text; called with no storage provider."""
    if any(text is not None for text in changes.values()):
        raise NoStorageProviderError


def checked_library_files(files: object) -> dict[str, str]:
    """``files`` as uploaded library files, each text under its key.

    Raises ``TypeError`` (not an object of strings) or ``ValueError`` (a bad key) naming what is wrong.

    A key is a canonical store key ending ``.jq``, relative to the directory the caller writes under, and no key is
    a directory of another.
    """
    if not isinstance(files, Mapping):
        raise TypeError("'files' must be an object of key to jq text")
    for key, text in files.items():
        try:
            safe_template_path(key)
        except UnsafeTemplatePathError as exc:
            raise ValueError(str(exc)) from exc
        if not key.endswith(JQ_FILE_SUFFIX):
            raise ValueError(f"jq library file key {key!r} must end with {JQ_FILE_SUFFIX!r}")
        if not isinstance(text, str):
            raise TypeError(f"jq library file {key!r} must be a string")
    keys = set(files)
    for key in sorted(keys):
        parts = key.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if ancestor in keys:
                raise ValueError(f"jq library file key {key!r} lies under the file key {ancestor!r}")
    return dict(files)


async def template_library_file(name: str) -> str | None:
    """The stored text of the state template ``name``'s jq file; ``None`` when it has none or no storage provider."""
    manager = tai42_app.storage.resource_manager
    if not manager.has_provider:
        return None
    return await stored_text(manager, template_file_id(name))


async def _changed(
    manager: ResourceManager, stored: frozenset[str], changes: JqLibraryChanges
) -> dict[str, str | None]:
    """``changes`` without the ones that leave the store as it is."""
    applied: dict[str, str | None] = {}
    for file_id, text in changes.items():
        if text is None:
            if file_id in stored:
                applied[file_id] = None
        elif file_id not in stored or await stored_text(manager, file_id) != text:
            applied[file_id] = text
    return applied
