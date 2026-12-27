"""The one owner of the stored jq library: its files' texts and the attachments' functions, built once and held.

The library is every ``.jq`` file under the stored directory :data:`~tai42_skeleton.jq_library.places.LIBRARY_DIR_ID`
(:mod:`~tai42_skeleton.jq_library.places` names where each writer's files live), with the functions of every template
attached on a state. The files are platform objects holding plain jq. The texts and the attachments are read, and the
:class:`~tai42_kit.utils.data.jq_library.JqLibrary` built of them in a compute worker, once, single-flight; the library
is held for every principal until an eviction reaches the directory or the process builds a new resource manager. An
attachment's write evicts the directory as a file's write does. Loads and evictions may run on different threads (each
event loop has its own), so the loads' watch lists and a load's decision to be held share one lock with the eviction
that drops the library.

A stored file, or a def of one, that is no plain jq refuses only the programs that call it: every other program runs.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from tai42_contract.template import TemplateEviction
from tai42_kit.compute import compute_pool
from tai42_kit.states.template_jq import TEMPLATE_PROGRAM_PREFIX
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, build_library
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.single_flight import SingleFlight

from tai42_skeleton.jq_library.places import LIBRARY_DIR_ID, check_library_file_ids
from tai42_skeleton.jq_library.reads import listed_file_text, stored_ids
from tai42_skeleton.template.reads import record_template_read
from tai42_skeleton.template.resource_manager import ResourceManager

if TYPE_CHECKING:
    from tai42_skeleton.states.service.functions import AttachedPrograms

__all__ = ["StoredJqLibrary", "build_held_library", "library_texts"]

logger = logging.getLogger(__name__)

# Def names a library file may not use: the attachments' functions are named with this prefix.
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

    def __init__(
        self,
        manager: Callable[[], ResourceManager],
        attached: Callable[[], Awaitable[Sequence[AttachedPrograms]]],
    ) -> None:
        """Load the files through the resource manager ``manager`` returns, and the attachments ``attached`` reads."""
        self._manager = manager
        self._attached = attached
        self._loaded: _Loaded | None = None
        self._flights: SingleFlight[int, _Loaded] = SingleFlight()
        # The evictions each load in flight has seen since it started.
        self._watching: list[list[TemplateEviction]] = []
        self._lock = threading.Lock()

    async def current(self) -> JqLibrary:
        """The library of the files under :data:`LIBRARY_DIR_ID` and of the attachments' functions.

        With no storage provider registered there are no files. The library is built on the first call after an
        eviction; the :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` refusing it is raised until an
        eviction reaches the directory. Any other failure propagates, held by nothing.
        """
        manager = self._manager()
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
            texts = await library_texts(manager, {}) if manager.has_provider else {}
            library = await build_held_library(texts, await self._attached())
            for refusal in library.unread.values():
                logger.warning("%s; its functions are not defined until it is written again", refusal)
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


async def build_held_library(texts: Mapping[str, str], attached: Sequence[AttachedPrograms]) -> JqLibrary:
    """The library the files' ``texts``, by file id, and the functions of ``attached`` make, built in a worker.

    Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the defs that refuse it.
    """
    if not texts and not attached:
        return NO_LIBRARY
    return await compute_pool().run(_build, dict(texts), list(attached), timeout=jq_settings().timeout_seconds)


def _build(texts: Mapping[str, str], attached: Sequence[AttachedPrograms]) -> JqLibrary:
    from tai42_skeleton.states.service.functions import library_functions

    return build_library(texts, library_functions(attached), reserved_prefixes=_RESERVED_PREFIXES)


def _reaches(eviction: TemplateEviction) -> bool:
    """Whether ``eviction`` drops a file under the library's directory, or the directory."""
    path = eviction.path
    if path is None:
        return True
    path = path.rstrip("/")
    if eviction.prefix and (path == LIBRARY_DIR_ID or LIBRARY_DIR_ID.startswith(path + "/")):
        return True
    return path.startswith(LIBRARY_DIR_ID + "/")


async def library_texts(manager: ResourceManager, changes: Mapping[str, str | None]) -> dict[str, str]:
    """The texts, by file id, of the ``.jq`` files under :data:`LIBRARY_DIR_ID` with ``changes`` applied.

    A changed file is its new text, every other its stored text, read from the store.
    """
    stored = await stored_ids(manager, LIBRARY_DIR_ID)
    ids = sorted((stored | changes.keys()) - {file for file, text in changes.items() if text is None})
    check_library_file_ids(ids)
    return {file_id: await _file_text(manager, file_id, changes) for file_id in ids}


async def _file_text(manager: ResourceManager, file_id: str, changes: Mapping[str, str | None]) -> str:
    """The text of the library file ``file_id``: its new text in ``changes``, else its stored text."""
    text = changes.get(file_id)
    if text is not None:
        return text
    return await listed_file_text(manager, file_id)
