"""The one owner of the stored jq library: its files' texts, read once, and the library each use renders from them.

The library is every ``.jq`` file under the stored directory :data:`~tai42_skeleton.jq_library.places.LIBRARY_DIR_ID`
(:mod:`~tai42_skeleton.jq_library.places` names where each writer's files live). The files are platform objects whose
texts are read once, single-flight, and held until an eviction reaches the directory or the process builds a new
resource manager. At every use each text renders through the resource manager as the acting principal, so a file reads a
stored text as the user whose program composes with it; the renders run at once, and a file that does not render for
that principal refuses that use, loudly, and is held by nothing. The rendered texts build one
:class:`~tai42_kit.utils.data.jq_library.JqLibrary`, proved once per text on the fleet through
:func:`~tai42_skeleton.jq_library.proof.ensure_proven` and memoized by the rendered texts' digest, so uses whose renders
are equal share it. Loads and evictions may run on different threads (each event loop has its own), so the loads' watch
lists, a load's decision to be held and the memo share one lock with the eviction that drops the texts. The files are
also holders of the stored texts they read: :func:`any_file_reads` answers whether one reads a text, and
:func:`library_candidate` builds the library a write of such a text leaves.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from tai42_contract.template import TemplatedText, TemplateEviction, TemplateRenderError
from tai42_kit.states.template_jq import TEMPLATE_PROGRAM_PREFIX
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, build_library
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.single_flight import SingleFlight

from tai42_skeleton.app.bus import WorkerBus
from tai42_skeleton.jq_library.places import LIBRARY_DIR_ID, check_library_file_ids
from tai42_skeleton.jq_library.proof import ensure_proven
from tai42_skeleton.jq_library.reads import listed_file_text, stored_ids
from tai42_skeleton.template.reads import record_template_read
from tai42_skeleton.template.resource_manager import ResourceManager

__all__ = ["StoredJqLibrary", "any_file_reads", "library_candidate", "library_texts"]

# Def names the library refuses: the platform's template programs are named with this prefix.
_RESERVED_PREFIXES: Final = (TEMPLATE_PROGRAM_PREFIX,)


@dataclass(frozen=True, eq=False)
class _Loaded:
    """One load's result through ``manager``: the stored texts by file id, or the error refusing their read."""

    manager: ResourceManager
    outcome: Mapping[str, str] | JqLibraryError

    def result(self) -> Mapping[str, str]:
        """The texts, or a fresh raise of the error refusing them."""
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
        # The built library, or the error refusing its build, by the digest of the rendered texts it was built from.
        self._built: OrderedDict[str, JqLibrary | JqLibraryError] = OrderedDict()
        self._builds: SingleFlight[str, JqLibrary | JqLibraryError] = SingleFlight()
        # The evictions each load in flight has seen since it started.
        self._watching: list[list[TemplateEviction]] = []
        self._lock = threading.Lock()

    async def current(self) -> JqLibrary:
        """The library the files under :data:`LIBRARY_DIR_ID` make as the acting principal renders them.

        With no storage provider registered there is no stored library: the empty one, read from nowhere. The texts
        are loaded on the first call after an eviction; the error refusing their read is raised until an eviction
        reaches the directory. A file that does not render for the acting principal raises
        :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming it, held by nothing. The library built from
        the rendered texts, or the ``JqLibraryError`` refusing it, is memoized by their digest, up to
        ``compiled_cache_size`` entries. A proof that ran out of budget
        (:class:`~tai42_kit.utils.data.jq_errors.JqLibraryProofTimeoutError`) is memoized by nothing, and any other
        failure propagates.
        """
        manager = self._manager()
        if not manager.has_provider:
            return NO_LIBRARY
        rendered = await _rendered(await self._held_texts(manager), manager.render_templated_text)
        key = _digest(rendered)
        with self._lock:
            built = self._built.get(key)
            if built is not None:
                self._built.move_to_end(key)
        if built is None:
            built = await self._builds.run(key, lambda: self._build(key, rendered))
        if isinstance(built, JqLibraryError):
            raise JqLibraryError(str(built)) from built
        return built

    async def texts(self) -> Mapping[str, str]:
        """The held texts by file id, loaded as :meth:`current` loads them; ``{}`` with no storage provider.

        The error refusing their read is raised as :meth:`current` raises it.
        """
        manager = self._manager()
        if not manager.has_provider:
            return {}
        return await self._held_texts(manager)

    async def _held_texts(self, manager: ResourceManager) -> Mapping[str, str]:
        loaded = self._loaded
        if loaded is None or loaded.manager is not manager:
            loaded = await self._flights.run(id(manager), lambda: self._load(manager))
        return loaded.result()

    def note_reads(self, files: Iterable[str]) -> None:
        """Record each library file id of ``files`` into the enclosing template reads blocks."""
        for file in files:
            record_template_read(file)

    def evicted(self, eviction: TemplateEviction) -> None:
        """Drop the held texts when ``eviction`` reaches their directory.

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
            loaded = _Loaded(manager, await library_texts(manager, {}))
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

    async def _build(self, key: str, rendered: Mapping[str, str]) -> JqLibrary | JqLibraryError:
        built: JqLibrary | JqLibraryError
        try:
            built = build_library(rendered, reserved_prefixes=_RESERVED_PREFIXES)
            await ensure_proven(built, self._bus())
        except JqLibraryError as exc:
            built = exc
        with self._lock:
            self._built[key] = built
            while len(self._built) > jq_settings().compiled_cache_size:
                self._built.popitem(last=False)
        return built


async def library_candidate(
    manager: ResourceManager,
    changes: Mapping[str, str | None],
    bus: WorkerBus,
    *,
    standing_in: Mapping[str, str] | None = None,
) -> JqLibrary:
    """The library the files under :data:`LIBRARY_DIR_ID` would make with ``changes`` applied, proved on ``bus``.

    ``changes`` maps a file id under the directory to its new text, or to ``None`` to leave the file out. Every text
    renders as the acting principal, as each use renders it; given ``standing_in``, each of its texts is read in
    place of the stored text at its id, as
    :meth:`~tai42_skeleton.template.resource_manager.ResourceManager.render_standing_in` reads it. Nothing is stored
    or held; the fleet remembers the proof, so the reload after the write compiles nothing. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the file (and def) that refuses the library or the
    file that does not render for the acting principal, and
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryProofTimeoutError` when its proof ran out of budget.
    """
    texts = await library_texts(manager, changes)
    if standing_in is None:
        rendered = await _rendered(texts, manager.render_templated_text)
    else:
        rendered = await _rendered(texts, lambda text: manager.render_standing_in(text, standing_in))
    candidate = build_library(rendered, reserved_prefixes=_RESERVED_PREFIXES)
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


async def any_file_reads(
    manager: ResourceManager, texts: Mapping[str, str], template_id: str, standing_in: Mapping[str, str]
) -> bool:
    """Whether a file of ``texts`` reads the stored text ``template_id`` as it renders, ``standing_in`` read in place.

    Answered as :meth:`~tai42_skeleton.template.resource_manager.ResourceManager.reads_text` answers it.
    """
    for text in texts.values():
        if await manager.reads_text(TemplatedText(content=text), template_id, standing_in):
            return True
    return False


async def library_texts(manager: ResourceManager, changes: Mapping[str, str | None]) -> dict[str, str]:
    """The texts, by file id, of the ``.jq`` files under :data:`LIBRARY_DIR_ID` with ``changes`` applied.

    A changed file is its new text, every other its stored text, read from the store.
    """
    stored = await stored_ids(manager, LIBRARY_DIR_ID)
    ids = sorted((stored | changes.keys()) - {file for file, text in changes.items() if text is None})
    check_library_file_ids(ids)
    return {file_id: await _file_text(manager, file_id, changes) for file_id in ids}


async def _rendered(texts: Mapping[str, str], render: Callable[[TemplatedText], Awaitable[str]]) -> dict[str, str]:
    """Each of ``texts`` rendered through ``render``, a resource manager's render as the acting principal, by file id.

    The renders run at once. Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the first file,
    in file id order, that does not render; any other failure of a render propagates, the first in that order.
    """
    outcomes = await asyncio.gather(
        *(render(TemplatedText(content=text)) for text in texts.values()),
        return_exceptions=True,
    )
    rendered: dict[str, str] = {}
    for file_id, outcome in zip(texts, outcomes, strict=True):
        if isinstance(outcome, TemplateRenderError):
            raise JqLibraryError(f"jq library file {file_id!r} does not render: {outcome}") from outcome
        if isinstance(outcome, BaseException):
            raise outcome
        rendered[file_id] = outcome
    return rendered


def _digest(rendered: Mapping[str, str]) -> str:
    """The digest of ``rendered``'s file ids and texts, in file id order."""
    digest = hashlib.sha256()
    for file_id, text in sorted(rendered.items()):
        for part in (file_id, text):
            encoded = part.encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
    return digest.hexdigest()


async def _file_text(manager: ResourceManager, file_id: str, changes: Mapping[str, str | None]) -> str:
    """The text of the library file ``file_id``: its new text in ``changes``, else its stored text."""
    text = changes.get(file_id)
    if text is not None:
        return text
    return await listed_file_text(manager, file_id)
