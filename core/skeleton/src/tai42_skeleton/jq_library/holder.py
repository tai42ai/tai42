"""The one owner of the stored jq library: its files' texts and the attachments' functions, built once and held.

The library is every ``.jq`` file under the stored directory :data:`~tai42_skeleton.jq_library.places.LIBRARY_DIR_ID`
(:mod:`~tai42_skeleton.jq_library.places` names where each writer's files live), with the functions of every template
attached on a state, which carry the attachment's declarations and parameters as their values. The files are platform
objects holding plain jq, each a file of the library while a record is of it. The texts, the records
and the attachments are read, and the
:class:`~tai42_kit.utils.data.jq_library.JqLibrary` built of them in a compute worker, once, single-flight; the library
is held until an eviction reaches the directory or the process builds a new resource manager, and each principal
composes in their view of it. An attachment's write and an ownership act evict the directory as a file's write does.
Loads and evictions may run on different threads (each
event loop has its own), so the loads' watch lists and a load's decision to be held share one lock with the eviction
that drops the library.

A stored file, or a def of one, that is no plain jq refuses only the programs that call it: every other program runs.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from tai42_contract.jq_library import FunctionText
from tai42_contract.ownership import EVERYONE, OwnedRecord
from tai42_contract.template import TemplateEviction
from tai42_kit.compute import compute_pool
from tai42_kit.states.template_jq import TEMPLATE_PROGRAM_PREFIX
from tai42_kit.utils.data.jq_errors import JqLibraryError, JqLibraryFileError
from tai42_kit.utils.data.jq_library import JqLibrary, build_library
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.single_flight import SingleFlight

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.jq_library.places import LIBRARY_DIR_ID, check_library_file_ids
from tai42_skeleton.jq_library.reads import listed_file_text, stored_ids
from tai42_skeleton.jq_library.sources import LibrarySources
from tai42_skeleton.template.reads import record_template_read
from tai42_skeleton.template.resource_manager import ResourceManager

if TYPE_CHECKING:
    from tai42_skeleton.states.service.functions import AttachedPrograms, StoredAttachedPrograms

__all__ = ["StoredJqLibrary", "build_held_library", "library_of", "library_texts", "view_for"]

logger = logging.getLogger(__name__)

# What the names of the attachments' functions and of their values begin with. A file that defines such a function
# refuses the library; a variable so named refuses the program that names it and those that reach a def naming it.
_RESERVED_PREFIXES: Final = (TEMPLATE_PROGRAM_PREFIX,)

# The library of a deployment with no library file and no attachment.
_EMPTY: Final = build_library({}, reserved_prefixes=_RESERVED_PREFIXES)

type _Readers = frozenset[str] | None
"""The principals in whose view a def is; ``None`` for every principal's."""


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
    """The stored jq library, the kit's :class:`~tai42_kit.utils.data.jq_library_provider.JqLibraryProvider`."""

    def __init__(
        self,
        manager: Callable[[], ResourceManager],
        sources: Callable[[], Awaitable[LibrarySources]],
    ) -> None:
        """Load the files through the resource manager ``manager`` returns, of the records ``sources`` reads."""
        self._manager = manager
        self._sources = sources
        self._loaded: _Loaded | None = None
        self._flights: SingleFlight[int, _Loaded] = SingleFlight()
        # The evictions each load in flight has seen since it started.
        self._watching: list[list[TemplateEviction]] = []
        self._lock = threading.Lock()

    async def current(self) -> JqLibrary:
        """The library whole, of every owner's files under :data:`LIBRARY_DIR_ID` and of the attachments' functions.

        With no storage provider registered there are no files. The library is built on the first call after an
        eviction; the :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` refusing it is raised until an
        eviction reaches the directory. Any other failure propagates, held by nothing.
        """
        manager = self._manager()
        loaded = self._loaded
        if loaded is None or loaded.manager is not manager:
            loaded = await self._flights.run(id(manager), lambda: self._load(manager))
        return loaded.result()

    async def view_of(self, owner: str | None) -> JqLibrary:
        """The library as the programs of the principal ``owner`` compose with it (:func:`view_for`)."""
        return view_for(await self.current(), owner)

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
            library = await library_of(manager, await self._sources())
            for file, reason in library.unread.items():
                refusal = JqLibraryFileError(file, reason)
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


def view_for(library: JqLibrary, owner: str | None) -> JqLibrary:
    """``library`` as the programs of the principal ``owner`` compose with it.

    With access control off there is one view, the deployment's, whoever ``owner`` is. With it on a view is a
    principal's: none named raises ``RuntimeError``.
    """
    if not access_control_settings().enable:
        return library.view_of(DEPLOYMENT_PRINCIPAL)
    if owner is None:
        raise RuntimeError("a view of the jq library is a principal's, and none is named")
    return library.view_of(owner)


async def library_of(manager: ResourceManager, sources: LibrarySources) -> JqLibrary:
    """The library the stored files ``sources`` has a record of make with its attachments' functions.

    With no storage provider there are no files. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` for a library that does not build.
    """
    if not manager.has_provider:
        return await build_held_library({}, {}, sources.attached)
    stored = await stored_ids(manager, LIBRARY_DIR_ID)
    check_library_file_ids(stored)
    for file_id in sorted(sources.files.keys() - stored):
        logger.warning("jq library file %r is not stored; it defines nothing until it is written again", file_id)
    records = {file_id: record for file_id, record in sources.records.items() if file_id in stored}
    return await build_held_library(await library_texts(manager, records, {}), records, sources.attached)


async def build_held_library(
    texts: Mapping[str, str], records: Mapping[str, OwnedRecord | None], attached: Sequence[StoredAttachedPrograms]
) -> JqLibrary:
    """The library the files' ``texts``, by file id, and the functions of ``attached`` make, built in a worker.

    ``records`` says whose each file is, ``None`` where that is not known: its defs are in every view, and their
    calls read in the view that composes them. Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming
    the defs that refuse it.
    """
    if not texts and not attached:
        return _EMPTY
    return await compute_pool().run(
        _build,
        dict(texts),
        {file_id: None if (record := records[file_id]) is None else record.owner for file_id in texts},
        {file_id: _file_readers(records[file_id]) for file_id in texts},
        [(one.programs, _readers(one.state_ownership)) for one in attached],
        timeout=jq_settings().timeout_seconds,
    )


def _file_readers(record: OwnedRecord | None) -> _Readers:
    """In whose view the defs of a file are: its owner's and its sharees', and everyone's for the deployment's own."""
    if record is None or (record.enabled and record.owner == DEPLOYMENT_PRINCIPAL):
        return None
    return _readers(record)


def _readers(record: OwnedRecord) -> _Readers:
    """The principals ``record`` is in the reach of: nobody's while disabled, everyone's with access control off."""
    if not record.enabled:
        return frozenset()
    if not access_control_settings().enable or record.shared_with == EVERYONE:
        return None
    return frozenset({record.owner, *(record.shared_with or ())})


def _build(
    texts: Mapping[str, str],
    owners: Mapping[str, str | None],
    readers: Mapping[str, _Readers],
    attached: Sequence[tuple[AttachedPrograms, _Readers]],
) -> JqLibrary:
    from tai42_skeleton.states.service.functions import library_functions

    functions: list[FunctionText] = []
    in_views = dict(readers)
    for programs, principals in attached:
        made = library_functions([programs])
        functions += made
        in_views.update({one.source: principals for one in made})
    return build_library(texts, functions, reserved_prefixes=_RESERVED_PREFIXES, owners=owners, readers=in_views)


def _reaches(eviction: TemplateEviction) -> bool:
    """Whether ``eviction`` drops a file under the library's directory, or the directory."""
    path = eviction.path
    if path is None:
        return True
    path = path.rstrip("/")
    if eviction.prefix and (path == LIBRARY_DIR_ID or LIBRARY_DIR_ID.startswith(path + "/")):
        return True
    return path.startswith(LIBRARY_DIR_ID + "/")


async def library_texts(
    manager: ResourceManager, file_ids: Collection[str], written: Mapping[str, str | None]
) -> dict[str, str]:
    """The text of each library file of ``file_ids``: its new text in ``written``, else its stored text."""
    texts: dict[str, str] = {}
    for file_id in sorted(file_ids):
        text = written.get(file_id)
        texts[file_id] = await listed_file_text(manager, file_id) if text is None else text
    return texts
