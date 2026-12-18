"""The one owner of the stored jq library: its load once, and its drop when the store evicts its files.

The library is every ``.jq`` file under the stored directory
:data:`~tai42_skeleton.jq_library.places.LIBRARY_DIR_ID` (:mod:`~tai42_skeleton.jq_library.places` names where each
writer's files live). A library file is jq text, read from the provider as the platform's own object and never
rendered, so a file reads no stored text; the files are built into one
:class:`~tai42_kit.utils.data.jq_library.JqLibrary`, one for every caller, and proved through
:func:`~tai42_skeleton.jq_library.proof.ensure_proven`. The load is single-flight; its result, the library or the
error that refuses it, is held until an eviction reaches the directory, or until the process builds a new resource
manager. Loads and evictions may run on different threads (each event loop has its own), so the loads' watch lists
and a load's decision to be held share one lock with the eviction that drops it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from tai42_contract.template import TemplateEviction
from tai42_kit.states.template_jq import TEMPLATE_PROGRAM_PREFIX
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, build_library
from tai42_kit.utils.single_flight import SingleFlight

from tai42_skeleton.app.bus import WorkerBus
from tai42_skeleton.jq_library.places import JQ_FILE_SUFFIX, LIBRARY_DIR_ID
from tai42_skeleton.jq_library.proof import ensure_proven
from tai42_skeleton.jq_library.reads import stored_ids, stored_text
from tai42_skeleton.template.reads import record_template_read
from tai42_skeleton.template.resource_manager import ResourceManager

__all__ = ["StoredJqLibrary", "library_candidate"]

# Def names the library refuses: the platform's template programs are named with this prefix.
_RESERVED_PREFIXES: Final = (TEMPLATE_PROGRAM_PREFIX,)


@dataclass(frozen=True, eq=False)
class _Loaded:
    """One load's result through ``manager``: the library, or the error refusing it."""

    manager: ResourceManager
    outcome: JqLibrary | JqLibraryError

    def result(self) -> JqLibrary:
        """The library, or a fresh raise of the error refusing it."""
        if isinstance(self.outcome, JqLibraryError):
            raise JqLibraryError(str(self.outcome)) from self.outcome
        return self.outcome


class StoredJqLibrary:
    """The stored jq library, the kit's :class:`~tai42_kit.utils.data.jq_library.JqLibraryProvider`."""

    def __init__(self, manager: Callable[[], ResourceManager], bus: Callable[[], WorkerBus]) -> None:
        """Load through the resource manager ``manager`` returns at each load, proving on the bus ``bus`` returns."""
        self._manager = manager
        self._bus = bus
        self._loaded: _Loaded | None = None
        self._flights: SingleFlight[int, _Loaded] = SingleFlight()
        # The evictions each load in flight has seen since it started.
        self._watching: list[list[TemplateEviction]] = []
        self._lock = threading.Lock()

    async def current(self) -> JqLibrary:
        """The library under :data:`LIBRARY_DIR_ID`, loaded on the first call after an eviction.

        With no storage provider registered there is no stored library: the empty one, read from nowhere. Raises
        the :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` that refused the library, until an eviction
        reaches it; any other failure of a load propagates and the next call loads again. A proof that ran out of
        budget (:class:`~tai42_kit.utils.data.jq_errors.JqLibraryProofTimeoutError`) is not held: the next call loads
        again.
        """
        manager = self._manager()
        if not manager.has_provider:
            return NO_LIBRARY
        loaded = self._loaded
        if loaded is None or loaded.manager is not manager:
            loaded = await self._flights.run(id(manager), lambda: self._load(manager))
        return loaded.result()

    def note_reads(self, files: Iterable[str]) -> None:
        """Record each library file id of ``files`` into the enclosing template reads blocks."""
        for file in files:
            record_template_read(file)

    def evicted(self, eviction: TemplateEviction) -> None:
        """Drop the held library when ``eviction`` reaches its directory.

        A load in flight is not joined by a later caller, and lands without being held when the eviction reaches
        the directory.
        """
        with self._lock:
            for seen in self._watching:
                seen.append(eviction)
            watched = bool(self._watching)
            loaded = self._loaded
            if loaded is not None and _reaches(eviction):
                self._loaded = None
        if watched:
            self._flights.detach(lambda _key: True)

    async def _load(self, manager: ResourceManager) -> _Loaded:
        seen: list[TemplateEviction] = []
        with self._lock:
            self._watching.append(seen)
        try:
            library = await _built(manager, {})
            await ensure_proven(library, self._bus())
            loaded = _Loaded(manager, library)
        except JqLibraryError as exc:
            loaded = _Loaded(manager, exc)
        except BaseException:
            with self._lock:
                self._watching.remove(seen)
            raise
        with self._lock:
            self._watching.remove(seen)
            if not any(_reaches(eviction) for eviction in seen):
                self._loaded = loaded
        return loaded


async def library_candidate(manager: ResourceManager, changes: Mapping[str, str | None], bus: WorkerBus) -> JqLibrary:
    """The library the stored files under :data:`LIBRARY_DIR_ID` would make with ``changes`` applied, proved on ``bus``.

    ``changes`` maps a file id under the directory to its new text, or to ``None`` to leave the file out. Nothing is
    stored or held; the fleet remembers the proof, so the reload after the write compiles nothing. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the file (and def) that refuses the library, and
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryProofTimeoutError` when its proof ran out of budget.
    """
    candidate = await _built(manager, changes)
    await ensure_proven(candidate, bus)
    return candidate


def _reaches(eviction: TemplateEviction) -> bool:
    """Whether ``eviction`` drops a file under the library's directory, or the directory."""
    path = eviction.path
    if path is None:
        return True
    path = path.rstrip("/")
    if eviction.prefix and (path == LIBRARY_DIR_ID or LIBRARY_DIR_ID.startswith(path + "/")):
        return True
    return path.startswith(LIBRARY_DIR_ID + "/")


async def _built(manager: ResourceManager, changes: Mapping[str, str | None]) -> JqLibrary:
    """The library, not yet proved, of the ``.jq`` files under the directory with ``changes`` applied.

    A changed file is its new text, every other its stored text, each as it is: a library file is never rendered.
    """
    stored = await stored_ids(manager, LIBRARY_DIR_ID)
    ids = sorted((stored | changes.keys()) - {file for file, text in changes.items() if text is None})
    stray = [file_id for file_id in ids if not file_id.endswith(JQ_FILE_SUFFIX)]
    if stray:
        raise JqLibraryError(f"jq library directory {LIBRARY_DIR_ID!r} holds files that are not .jq files: {stray}")
    files = {file_id: await _file_text(manager, file_id, changes) for file_id in ids}
    return build_library(files, reserved_prefixes=_RESERVED_PREFIXES)


async def _file_text(manager: ResourceManager, file_id: str, changes: Mapping[str, str | None]) -> str:
    """The text of the library file ``file_id``: its new text in ``changes``, else its stored text."""
    text = changes.get(file_id)
    if text is not None:
        return text
    try:
        stored = await stored_text(manager, file_id)
    except UnicodeDecodeError as exc:
        raise JqLibraryError(f"jq library file {file_id!r} is not UTF-8 text") from exc
    if stored is None:
        raise JqLibraryError(f"jq library file {file_id!r} is not stored")
    return stored
