"""The one checked write of the stored jq library: every door that changes a file under it writes through here.

A write runs, one writer at a time across the fleet (the bus lock named :data:`LIBRARY_LOCK_NAME`), against the
files stored when it starts: its changes are computed from a fresh listing, the library they make is built, the defs
of the files it writes are compiled in it, each def's calls read in its owner's view, and every file it removes is
checked deletable. Only then does the caller's block run, with the writer's view of that library pinned as the current
one, and :meth:`LibraryWrite.commit` stores the changes under one fleet eviction of the whole library place.

A library file is stored as plain jq: a door whose writer may write a template renders it once, as the writer, and
stores its defs as the kit spells them (:func:`rendered_library_files`).

Lock order: the record lock of each file written is outer, the library lock (fleet, ``bus.exclusive("jq-library")``)
inside it and the states attachments lock inside that; no code path takes one of them and then an outer one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Set
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.ownership import OwnedRecord
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND, JqLibraryFileOwnership
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.compute import compute_pool
from tai42_kit.template.path_guard import UnsafeTemplatePathError, safe_template_path
from tai42_kit.utils.data.jq_errors import JqLibraryFileError
from tai42_kit.utils.data.jq_library import spelled_files
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.data.jq_util import library_refusals

from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.jq_library.evictions import LIBRARY_EVICTION
from tai42_skeleton.jq_library.holder import build_held_library, library_texts, view_for
from tai42_skeleton.jq_library.places import (
    JQ_FILE_SUFFIX,
    LIBRARY_DIR_ID,
    check_library_file_ids,
    library_file_refusal,
    template_file_id,
)
from tai42_skeleton.jq_library.reads import stored_ids, stored_text
from tai42_skeleton.jq_library.sources import LibrarySources, library_sources
from tai42_skeleton.jq_library.store import require_library_store
from tai42_skeleton.ownership.standing import acting_owner, creating_owner
from tai42_skeleton.template.errors import IncludeNotFoundError, NoStorageProviderError
from tai42_skeleton.template.resource_manager import ResourceManager

__all__ = [
    "LIBRARY_LOCK_NAME",
    "JqLibraryChanges",
    "LibraryWrite",
    "StoredLibraryFiles",
    "checked_library_files",
    "checked_library_write",
    "rendered_library_files",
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
    sources: LibrarySources
    """The records of the stored files, read under the library lock."""
    refusals: tuple[str, ...] = ()
    """Why each written file that does not compile is refused; only a write of files as archived holds any."""

    async def commit(
        self,
        *,
        on_stored: Callable[[str], None] | None = None,
        store_records: Callable[[], Awaitable[None]] | None = None,
    ) -> FleetResult | None:
        """Store :attr:`changes` under one fleet eviction of the library place; ``None`` with nothing to store.

        ``store_records`` stores what the files' records change with them, after the files, under the same eviction;
        with no database to hold the records, nothing is stored and the refusal names the setting.

        Every process stores them, a forked job child as well. Deletes run first: a new file's id may name a
        directory where a removed file stands. A failure of a delete or a store, a removed file a stored object came
        to hold included, still publishes the eviction, then raises
        :class:`~tai42_skeleton.operations._broadcast.FleetBroadcastError` from it. ``on_stored`` is told each file id
        as its text is stored, so a caller knows what stands after such a failure.
        """
        from tai42_skeleton.operations._broadcast import broadcast_after_change

        if not self.changes and store_records is None:
            return None
        if store_records is not None:
            require_library_store()
        removed = sorted(file_id for file_id, text in self.changes.items() if text is None)
        written = sorted((file_id, text) for file_id, text in self.changes.items() if text is not None)

        async def write() -> None:
            for file_id in removed:
                await self.manager.delete_template(file_id, standing=nullcontext())
            for file_id, text in written:
                await self.manager.upload_template(file_id, text)
                if on_stored is not None:
                    on_stored(file_id)
            if store_records is not None:
                await store_records()

        _, report = await broadcast_after_change(
            LIBRARY_EVICTION,
            write,
            publish_on_failure=(Exception,),
        )
        return FleetResult.model_validate(report)


@dataclass(frozen=True)
class StoredLibraryFiles:
    """The library as a write finds it: the ids of its stored files, and whose each is."""

    ids: frozenset[str]
    sources: LibrarySources


@asynccontextmanager
async def checked_library_write(
    changes: Callable[[StoredLibraryFiles], JqLibraryChanges], *, archived: Mapping[str, OwnedRecord] | None = None
) -> AsyncIterator[LibraryWrite]:
    """Hold the library lock and yield the checked write of the changes ``changes`` makes of the stored files.

    ``changes`` is called once the lock is held; its texts are plain jq. The candidate is the library the changed
    files make with the stored attachments' functions, a written file no record is of the writer's own. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` when it does not build, or when a def of a file
    ``changes`` writes does not compile in it (naming the file and def); nothing else stored is compiled. With
    ``archived``, the archived records of the uploaded files by file id, the files are written as archived: each
    compiles as its archived owner's, a template's file no template stands for in every view, and one that does not
    compile is written all the same, its refusal in :attr:`LibraryWrite.refusals`.
    A file to remove that a stored object holds raises the template layer's
    :class:`~tai42_skeleton.template.errors.StoredObjectHeldError` (or
    :class:`~tai42_skeleton.template.errors.HolderUnreadableError`). The writer's view of the candidate stays pinned as
    the current library for the caller's block, and the lock is held until the block ends. Changes that leave every
    stored file as it is build and check nothing, those of an archive excepted, and yield a write of nothing; the lock
    is still held for the caller's block. With no storage provider there is no stored library: a change that stores a
    text raises :class:`~tai42_skeleton.template.errors.NoStorageProviderError`, and any other yields a write of
    nothing.
    """
    from tai42_skeleton.app import instance

    manager = tai42_app.storage.resource_manager
    async with instance.app.bus.exclusive(LIBRARY_LOCK_NAME):
        sources = await library_sources(instance.app._states_service)
        if not manager.has_provider:
            if any(text is not None for text in changes(StoredLibraryFiles(frozenset(), sources)).values()):
                raise NoStorageProviderError
            yield LibraryWrite(manager, {}, sources)
            return
        stored = await stored_ids(manager, LIBRARY_DIR_ID)
        records = {file_id: record for file_id, record in sources.records.items() if file_id in stored}
        named = changes(StoredLibraryFiles(frozenset(records), sources))
        written = {file_id for file_id, text in named.items() if text is not None}
        applied = await _changed(manager, stored, named)
        if not applied and (archived is None or not written):
            yield LibraryWrite(manager, {}, sources)
            return
        check_library_file_ids(stored | written)
        after: dict[str, OwnedRecord | None] = {
            **{file_id: record for file_id, record in records.items() if file_id not in named},
            **_written_records(written, sources.records, archived),
        }
        candidate = await build_held_library(await library_texts(manager, after, named), after, sources.attached)
        refusals = await library_refusals(candidate, written)
        if refusals and archived is None:
            raise library_file_refusal(refusals[0].file, refusals[0].reason) from refusals[0]
        await manager.refuse_held_objects(sorted(file_id for file_id, text in applied.items() if text is None))
        writer = acting_owner()
        # A write no principal makes composes nothing in its block.
        with nullcontext() if writer is None else pinned(view_for(candidate, writer)):
            named_refusals = tuple(str(library_file_refusal(one.file, one.reason)) for one in refusals)
            yield LibraryWrite(manager, applied, sources, named_refusals)


def _written_records(
    written: Set[str], standing: Mapping[str, OwnedRecord], archived: Mapping[str, OwnedRecord] | None
) -> dict[str, OwnedRecord | None]:
    """Whose each of the files ``written`` is after the write, ``None`` where the archive does not say."""
    if archived is not None:
        return {file_id: archived.get(file_id) or standing.get(file_id) for file_id in written}
    if written <= standing.keys():
        return {file_id: standing[file_id] for file_id in written}
    created = JqLibraryFileOwnership(owner=creating_owner(JQ_LIBRARY_FILE_KIND))
    return {file_id: standing.get(file_id, created) for file_id in written}


async def rendered_library_files(files: Mapping[str, str]) -> dict[str, str]:
    """The copy to store of each text of ``files``, by file id: rendered as the acting principal, its defs alone.

    Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the first file, in the order of ``files``,
    that does not render, or, all rendered, the first that is not a run of top-level defs; any other failure of a
    render propagates, the first in that order.
    """
    render = tai42_app.storage.resource_manager.render_templated_text
    outcomes = await asyncio.gather(
        *(render(TemplatedText(content=text)) for text in files.values()),
        return_exceptions=True,
    )
    rendered: dict[str, str] = {}
    for file_id, outcome in zip(files, outcomes, strict=True):
        if isinstance(outcome, IncludeNotFoundError):
            raise library_file_refusal(file_id, f" includes {outcome.include_id}, which does not exist") from outcome
        if isinstance(outcome, TemplateRenderError):
            raise library_file_refusal(file_id, f" does not render: {outcome}") from outcome
        if isinstance(outcome, BaseException):
            raise outcome
        rendered[file_id] = outcome
    if not rendered:
        return {}
    try:
        return await compute_pool().run(spelled_files, rendered, timeout=jq_settings().timeout_seconds)
    except JqLibraryFileError as exc:
        raise library_file_refusal(exc.file, exc.reason) from exc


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
