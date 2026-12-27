"""The one checked write of the stored jq library: every door that changes a file under it writes through here.

A write runs, one writer at a time across the fleet (the bus lock named :data:`LIBRARY_LOCK_NAME`), against the
files stored when it starts: its changes are computed from a fresh listing, the library they make is built, the defs
of the files it writes are compiled in it, and every file it removes is checked deletable. Only then does the
caller's block run, with that library pinned as the current one, and :meth:`LibraryWrite.commit` stores the changes
under one fleet eviction of the whole library place.

A library file is stored as plain jq: a door whose writer may write a template renders it once, as the writer
(:func:`rendered_library_files`), before the write.

Lock order: the library lock (fleet, ``bus.exclusive("jq-library")``) is outer and the states attachments lock is
inner; the set door and the backup library section take only the outer one; no code path takes the attachments
lock and then the library lock.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.template.path_guard import UnsafeTemplatePathError, safe_template_path
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import pinned
from tai42_kit.utils.data.jq_util import library_refusals

from tai42_skeleton.app.bus import FleetResult
from tai42_skeleton.jq_library.evictions import LIBRARY_EVICTION
from tai42_skeleton.jq_library.holder import build_held_library, library_texts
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
    refusals: tuple[str, ...] = ()
    """Why each written file that does not compile is refused; only a write of files as archived holds any."""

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
            LIBRARY_EVICTION,
            write,
            publish_on_failure=(Exception,),
        )
        return FleetResult.model_validate(report)


@asynccontextmanager
async def checked_library_write(
    changes: Callable[[frozenset[str]], JqLibraryChanges], *, as_archived: bool = False
) -> AsyncIterator[LibraryWrite]:
    """Hold the library lock and yield the checked write of the changes ``changes`` makes of the stored ids.

    ``changes`` is called with every id stored under :data:`LIBRARY_DIR_ID` once the lock is held; its texts are plain
    jq. The candidate is the library the changed files make with the stored attachments' functions. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` when it does not build, or when a def of a file
    ``changes`` writes does not compile in it (naming the file and def); nothing else stored is compiled. With
    ``as_archived`` a file that does not compile is written all the same, its refusal in :attr:`LibraryWrite.refusals`.
    A file to remove that a stored object holds raises the template layer's
    :class:`~tai42_skeleton.template.errors.StoredObjectHeldError` (or
    :class:`~tai42_skeleton.template.errors.HolderUnreadableError`). The candidate stays pinned as the current library
    for the caller's block, and the lock is held until the block ends. Changes that leave every stored file as it is
    build and check nothing and yield a write of nothing; the lock is still held for the caller's block. With no
    storage provider there is no stored library: a change that stores a text raises
    :class:`~tai42_skeleton.template.errors.NoStorageProviderError`, and any other yields a write of nothing.
    """
    from tai42_skeleton.app import instance

    manager = tai42_app.storage.resource_manager
    async with instance.app.bus.exclusive(LIBRARY_LOCK_NAME):
        if not manager.has_provider:
            if any(text is not None for text in changes(frozenset()).values()):
                raise NoStorageProviderError
            yield LibraryWrite(manager, {})
            return
        stored = await stored_ids(manager, LIBRARY_DIR_ID)
        named = changes(stored)
        applied = await _changed(manager, stored, named)
        if not applied:
            yield LibraryWrite(manager, {})
            return
        candidate = await build_held_library(
            await library_texts(manager, applied), await instance.app._states_service.attached_programs()
        )
        with pinned(candidate):
            refusals = await library_refusals(candidate, {id_ for id_, text in named.items() if text is not None})
            if refusals and not as_archived:
                raise refusals[0]
            await manager.refuse_held_objects(sorted(file_id for file_id, text in applied.items() if text is None))
            yield LibraryWrite(manager, applied, tuple(str(refusal) for refusal in refusals))


async def rendered_library_files(files: Mapping[str, str]) -> dict[str, str]:
    """Each text of ``files``, by file id, rendered as the acting principal: the plain jq to store.

    Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the first file, in the order of ``files``,
    that does not render; any other failure of a render propagates, the first in that order.
    """
    render = tai42_app.storage.resource_manager.render_templated_text
    outcomes = await asyncio.gather(
        *(render(TemplatedText(content=text)) for text in files.values()),
        return_exceptions=True,
    )
    rendered: dict[str, str] = {}
    for file_id, outcome in zip(files, outcomes, strict=True):
        if isinstance(outcome, TemplateRenderError):
            raise JqLibraryError(f"jq library file {file_id!r} does not render: {outcome}") from outcome
        if isinstance(outcome, BaseException):
            raise outcome
        rendered[file_id] = outcome
    return rendered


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
