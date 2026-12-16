"""The one owner of the stored jq library: where it lives, its load once, and its drop when the store evicts its files.

The library is every ``.jq`` file under the stored directory :data:`LIBRARY_DIR_ID`, each rendered as a stored
template and built into one :class:`~tai42_kit.utils.data.jq_library.JqLibrary`. The directory has two children,
each with one writer: :data:`LIBRARY_FILES_DIR_ID`, the uploaded library files, and
:data:`TEMPLATE_FILES_DIR_ID`, the one file each state template brings. The load is single-flight; its result, the
library or the error that refuses it, is held until an eviction reaches the directory or a template a file
rendered, or until the process builds a new resource manager. Loads and evictions may run on different threads
(each event loop has its own), so the loads' watch lists and a load's decision to be held share one lock with the
eviction that drops it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from tai42_contract.template import TemplatedText, TemplateEviction, TemplateRenderError
from tai42_kit.states.template_jq import TEMPLATE_PROGRAM_PREFIX
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, build_library, verify_library
from tai42_kit.utils.single_flight import SingleFlight

from tai42_skeleton.template.reads import record_template_read, template_reads, unrecorded_reads
from tai42_skeleton.template.resource_manager import ResourceManager

__all__ = [
    "JQ_FILE_SUFFIX",
    "LIBRARY_DIR_ID",
    "LIBRARY_FILES_DIR_ID",
    "TEMPLATE_FILES_DIR_ID",
    "StoredJqLibrary",
    "library_candidate",
    "template_file_id",
    "template_name",
    "uploaded_file_id",
]

LIBRARY_DIR_ID: Final = "jq-library"
"""The stored directory the jq library is loaded from."""
LIBRARY_FILES_DIR_ID: Final = f"{LIBRARY_DIR_ID}/files"
"""Where the uploaded library files live, each under its own key."""
TEMPLATE_FILES_DIR_ID: Final = f"{LIBRARY_DIR_ID}/state-templates"
"""Where each state template's jq file lives."""

JQ_FILE_SUFFIX: Final = ".jq"
"""The suffix every stored jq library file's id ends with."""
# Def names the library refuses: the platform's template programs are named with this prefix.
_RESERVED_PREFIXES: Final = (TEMPLATE_PROGRAM_PREFIX,)


def uploaded_file_id(key: str) -> str:
    """The stored id of the uploaded library file ``key``, a store key relative to :data:`LIBRARY_FILES_DIR_ID`."""
    return f"{LIBRARY_FILES_DIR_ID}/{key}"


def template_file_id(name: str) -> str:
    """The stored id of the jq file of the state template ``name``."""
    return f"{TEMPLATE_FILES_DIR_ID}/{name}{JQ_FILE_SUFFIX}"


def template_name(file_id: str) -> str | None:
    """The state template whose jq file is ``file_id``; ``None`` for any other id.

    The inverse of :func:`template_file_id`.
    """
    head = f"{TEMPLATE_FILES_DIR_ID}/"
    if not file_id.startswith(head) or not file_id.endswith(JQ_FILE_SUFFIX):
        return None
    name = file_id[len(head) : -len(JQ_FILE_SUFFIX)]
    return name if name and "/" not in name else None


@dataclass(frozen=True, eq=False)
class _Loaded:
    """One load's result through ``manager``: the library, or the error refusing it."""

    manager: ResourceManager
    outcome: JqLibrary | JqLibraryError
    sources: Mapping[str, frozenset[str]]
    """Each file id and every template id its render read, itself included."""

    def result(self) -> JqLibrary:
        """The library, or a fresh raise of the error refusing it."""
        if isinstance(self.outcome, JqLibraryError):
            raise JqLibraryError(str(self.outcome)) from self.outcome
        return self.outcome


class StoredJqLibrary:
    """The stored jq library, the kit's :class:`~tai42_kit.utils.data.jq_library.JqLibraryProvider`."""

    def __init__(self, manager: Callable[[], ResourceManager]) -> None:
        """Load through the resource manager ``manager`` returns at each load."""
        self._manager = manager
        self._loaded: _Loaded | None = None
        self._flights: SingleFlight[int, _Loaded] = SingleFlight()
        # The evictions each load in flight has seen since it started.
        self._watching: list[list[TemplateEviction]] = []
        self._lock = threading.Lock()

    async def current(self) -> JqLibrary:
        """The library under :data:`LIBRARY_DIR_ID`, loaded on the first call after an eviction.

        With no storage provider registered there is no stored library: the empty one, read from nowhere. Raises
        the :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` that refused the library, until an eviction
        reaches it; any other failure of a load propagates and the next call loads again.
        """
        manager = self._manager()
        if not manager.has_provider:
            return NO_LIBRARY
        loaded = self._loaded
        if loaded is None or loaded.manager is not manager:
            loaded = await self._flights.run(id(manager), lambda: self._load(manager))
        return loaded.result()

    def note_reads(self, files: Iterable[str]) -> None:
        """Record every template the renders of ``files`` read into the enclosing template reads blocks."""
        sources = self._loaded.sources if self._loaded is not None else {}
        for file in files:
            for template_id in sources.get(file, (file,)):
                record_template_read(template_id)

    def evicted(self, eviction: TemplateEviction) -> None:
        """Drop the held library when ``eviction`` reaches its directory or a template a file rendered.

        A load in flight is not joined by a later caller, and lands without being held when the eviction reaches
        what it read.
        """
        with self._lock:
            for seen in self._watching:
                seen.append(eviction)
            watched = bool(self._watching)
            loaded = self._loaded
            if loaded is not None and _reaches(eviction, loaded.sources):
                self._loaded = None
        if watched:
            self._flights.detach(lambda _key: True)

    async def _load(self, manager: ResourceManager) -> _Loaded:
        with unrecorded_reads():
            seen: list[TemplateEviction] = []
            with self._lock:
                self._watching.append(seen)
            sources: dict[str, frozenset[str]] = {}
            try:
                loaded = _Loaded(manager, await _built(manager, {}, sources), sources)
            except JqLibraryError as exc:
                loaded = _Loaded(manager, exc, sources)
            except BaseException:
                with self._lock:
                    self._watching.remove(seen)
                raise
            with self._lock:
                self._watching.remove(seen)
                if not any(_reaches(eviction, sources) for eviction in seen):
                    self._loaded = loaded
            return loaded


async def library_candidate(manager: ResourceManager, changes: Mapping[str, str | None]) -> JqLibrary:
    """The verified library the stored files under :data:`LIBRARY_DIR_ID` would make with ``changes`` applied.

    ``changes`` maps a file id under the directory to its new text, or to ``None`` to leave the file out. Nothing is
    stored or held. Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the file (and def) that
    refuses the library.
    """
    with unrecorded_reads():
        return await _built(manager, changes, {})


def _reaches(eviction: TemplateEviction, sources: Mapping[str, frozenset[str]]) -> bool:
    """Whether ``eviction`` drops a file under the library's directory, the directory, or a template a file read."""
    path = eviction.path
    if path is None:
        return True
    path = path.rstrip("/")
    if eviction.prefix and (path == LIBRARY_DIR_ID or LIBRARY_DIR_ID.startswith(path + "/")):
        return True
    if path.startswith(LIBRARY_DIR_ID + "/"):
        return True
    return any(eviction.covers(template_id) for reads in sources.values() for template_id in reads)


async def _built(
    manager: ResourceManager, changes: Mapping[str, str | None], sources: dict[str, frozenset[str]]
) -> JqLibrary:
    """The verified library of the ``.jq`` files under the directory with ``changes`` applied.

    A changed file renders from its new text, every other from the store; ``sources`` gets what each render read.
    """
    stored = set(await manager.list_resources(LIBRARY_DIR_ID))
    ids = sorted((stored | changes.keys()) - {file for file, text in changes.items() if text is None})
    stray = [template_id for template_id in ids if not template_id.endswith(JQ_FILE_SUFFIX)]
    if stray:
        raise JqLibraryError(f"jq library directory {LIBRARY_DIR_ID!r} holds files that are not .jq files: {stray}")
    files: dict[str, str] = {}
    for template_id in ids:
        text = changes.get(template_id)
        with template_reads() as reads:
            try:
                files[template_id] = await (
                    manager.render_by_id(template_id)
                    if text is None
                    else manager.render_templated_text(TemplatedText(content=text))
                )
            except TemplateRenderError as exc:
                raise JqLibraryError(f"jq library file {template_id!r} does not render: {exc}") from exc
            finally:
                sources[template_id] = frozenset({template_id, *reads})
    library = build_library(files, reserved_prefixes=_RESERVED_PREFIXES)
    await verify_library(library)
    return library
