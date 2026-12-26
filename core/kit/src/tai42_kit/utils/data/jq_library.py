"""The jq library: stored jq defs every jq program may call by name, built once and composed into each program.

A library is built from files of top-level defs (:func:`build_library`) and proven to compile, every def called
once (:func:`verify_library`). Before a program is compiled, evaluated or analysed, :func:`compose_prelude` puts the
library defs the program calls, and of the caller's prelude the defs it reaches, in front of the expression; a program
too large to be read, or that cannot be, gets every library def its names reach and that prelude whole. The library
comes from the bound :class:`JqLibraryProvider` (:func:`bind_library_provider`), or from the library :func:`pinned` in
the current context.
"""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import importlib.metadata
import re
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Final, Protocol

from cachetools import LRUCache

from tai42_kit.compute import compute_pool
from tai42_kit.settings import register_settings_reset
from tai42_kit.utils.data.jq_errors import (
    JqCacheBoundError,
    JqCompileError,
    JqLibraryError,
    JqLibraryProofTimeoutError,
)
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.free_calls import SYNTAX_CALLED_NAMES, free_calls
from tai42_kit.utils.data.jq_reads.prelude_defs import PreludeDef, prelude_definitions, reach
from tai42_kit.utils.data.jq_reads.tokens import Token, spell, tokenize
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.data.jq_worker import (
    ComposedDef,
    JqSource,
    PlacedDef,
    check_compile_job,
    library_lines,
    screen_source,
)

__all__ = [
    "NO_LIBRARY",
    "Composition",
    "JqLibrary",
    "JqLibraryProvider",
    "LibraryDef",
    "bind_library_provider",
    "build_library",
    "compose_prelude",
    "current_library",
    "library_proof_id",
    "library_sources_digest",
    "pinned",
    "verify_library",
]

# The most bytes of a program's text and prelude together that are read for their calls. They are read on the caller's
# thread, and a byte of dense jq takes a few µs, so one read holds the thread a few tenths of a second at most. A larger
# pair composes by its names, which are found in a small part of the time a byte.
_READ_BYTES: Final = 128 * 1024
# Every name a program that is not read may call a library def by.
_IDENTIFIER: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# What the reader raises for a text it cannot read.
_UNREADABLE: Final = (UnboundedProgramError, RecursionError)


@dataclass(frozen=True)
class LibraryDef:
    """One top-level def of the library."""

    name: str
    arity: int
    file: str
    """The id of the file that defines it."""
    text: str
    """Its spelled jq text, ``def`` to ``;``."""
    calls: frozenset[str]
    """Every ``name/arity`` it calls that its parameters, its inner defs and itself do not bind."""
    line: int
    """The line of the library text its text starts on, ``1`` for the first."""


@dataclass(frozen=True)
class Composition:
    """A program's prelude: the library defs it calls in front of what it needs of the caller's own prelude."""

    prelude: str
    library: tuple[ComposedDef, ...]
    """The library defs, in prelude order, where each sits in ``prelude``."""
    own: tuple[PlacedDef, ...] = ()
    """The defs of the caller's prelude that follow them; empty where that prelude is kept whole."""

    @property
    def files(self) -> frozenset[str]:
        """The ids of the files the library defs come from."""
        return frozenset(definition.file for definition in self.library)

    @property
    def library_lines(self) -> int:
        """How many of the prelude's first lines are library defs."""
        return library_lines(self.library)


@dataclass(frozen=True, slots=True)
class _CallersDef:
    """One def of a caller's prelude."""

    name: str
    arity: int
    position: int
    """Its place in the prelude, ``0`` for the first."""
    text: str
    """Its spelled jq text, ``def`` to ``;``."""
    calls: tuple[str, ...]
    """The names it calls free, each once."""


type _CallersDefs = Mapping[str, tuple[_CallersDef, ...]]
"""The defs of a caller's prelude by name, in prelude order."""


@dataclass(frozen=True, slots=True)
class _Memoized:
    value: Composition | _CallersDefs
    weight: int
    """The UTF-8 length of the program text a composition stands for, or of the prelude the defs were read from."""


@dataclass(frozen=True, eq=False)
class JqLibrary:
    """A built library: its defs in dependency order, each after every library def it calls."""

    text: str
    """The defs' texts in order, one def per line (a def's string may hold more)."""
    digest: str
    """sha256 of ``text``."""
    defs: tuple[LibraryDef, ...]
    by_name: Mapping[str, tuple[LibraryDef, ...]]
    """The defs of each name, over every arity, in library order."""
    files: tuple[str, ...]
    """The ids of the files the library was built from, sorted."""
    sources_digest: str
    """The digest of the files it was built from, ids and texts (:func:`library_sources_digest`)."""

    def compose(self, text: str, prelude: str) -> Composition:
        """The prelude of the program ``text``: the library defs it calls, then the defs of ``prelude`` it reaches.

        A def of ``prelude`` is reached by a call ``text`` makes and, transitively, by a call of a reached def; one of
        a function jq's own syntax calls is always kept. A library def is reached by a call of ``text``, of a kept
        prelude def or of a reached library def. A call reaches the defs of its name over every arity. A program whose
        text and prelude together are at most 128 KiB is read for its calls; a larger one, or one the reader cannot
        read, composes the defs its names reach, its prelude whole: never fewer defs than jq resolves.

        Memoized in one memo for the whole process, keyed by the library's :attr:`sources_digest`, holding as many
        bytes of program text (``text`` and the composed prelude) and of split preludes as a worker holds of compiled
        program source, the least recently used dropped first; a program that is larger raises
        :class:`JqCacheBoundError`, as the worker would, and one whose text or prelude alone is larger does so before
        it is composed.
        """
        if not self.defs and not prelude:
            return Composition("", ())
        prelude_bytes = _encoded(prelude)
        key = (self.sources_digest, text, hashlib.sha256(prelude_bytes).hexdigest())
        with _compositions_lock:
            memo = _composition_memo()
            bound = int(memo.maxsize)
            entry = memo.get(key)
        if entry is not None and isinstance(entry.value, Composition):
            return entry.value
        text_size = len(_encoded(text))
        _refuse_over(bound, max(text_size, len(prelude_bytes)))
        composition = self._composed(text, prelude, readable=text_size + len(prelude_bytes) <= _READ_BYTES)
        _memoize(key, composition, text_size + len(_encoded(composition.prelude)))
        return composition

    def _composed(self, text: str, prelude: str, *, readable: bool) -> Composition:
        if not readable:
            return self._composed_by_names(text, prelude)
        try:
            return self._composed_by_calls(text, prelude)
        except _UNREADABLE:
            return self._composed_by_names(text, prelude)

    def _composed_by_names(self, text: str, prelude: str) -> Composition:
        """The composition by every identifier the program and its prelude hold, that prelude whole."""
        if not self.defs:
            return Composition(prelude, ())
        names = {*_IDENTIFIER.findall(text), *_IDENTIFIER.findall(prelude)}
        return _composition(self._reached(names), prelude)

    def _composed_by_calls(self, text: str, prelude: str) -> Composition:
        """The composition by the calls the program and the kept defs of its prelude make.

        Raises one of ``_UNREADABLE`` for a text or a prelude the reader cannot read.
        """
        called = _names(free_calls(tokenize(text)))
        own = sorted(
            reach(called | SYNTAX_CALLED_NAMES, _callers_defs(prelude), lambda definition: definition.calls),
            key=lambda definition: definition.position,
        )
        library = self._reached(called.union(*(definition.calls for definition in own)))
        composition = _composition(library, "\n".join(definition.text for definition in own))
        placed = tuple(
            PlacedDef(first_line, lines, f"{definition.name}/{definition.arity}")
            for definition, (first_line, lines) in zip(
                own, _line_spans((definition.text for definition in own), composition.library_lines + 1), strict=True
            )
        )
        return replace(composition, own=placed)

    def _reached(self, names: Set[str]) -> list[LibraryDef]:
        """The library defs ``names`` reach, in library order."""
        reached = reach(names & self.by_name.keys(), self.by_name, lambda definition: _names(definition.calls))
        return sorted(reached, key=lambda definition: definition.line)


def _callers_defs(prelude: str) -> _CallersDefs:
    """The defs of a caller's ``prelude``, split once for all the programs that carry it.

    Raises one of ``_UNREADABLE`` for a prelude the reader cannot read.
    """
    encoded = _encoded(prelude)
    key = ("prelude", hashlib.sha256(encoded).hexdigest())
    with _compositions_lock:
        entry = _composition_memo().get(key)
    if entry is not None and not isinstance(entry.value, Composition):
        return entry.value
    gathered: dict[str, list[_CallersDef]] = {}
    for definition in prelude_definitions(tokenize(prelude)):
        held = _CallersDef(
            name=definition.name,
            arity=definition.arity,
            position=definition.position,
            text=_spelled(definition),
            calls=tuple(_names(free_calls(definition.definition))),
        )
        gathered.setdefault(held.name, []).append(held)
    by_name = {name: tuple(defs) for name, defs in gathered.items()}
    _memoize(key, by_name, len(encoded))
    return by_name


def _composition(library: Sequence[LibraryDef], own_prelude: str) -> Composition:
    """``library`` in front of ``own_prelude``."""
    library_text = "".join(f"{definition.text}\n" for definition in library)
    return Composition(library_text + own_prelude, _composed_defs(library))


def _encoded(text: str) -> bytes:
    """``text`` as UTF-8, a lone surrogate included: refusing text that is not valid Unicode is the compile's to do."""
    return text.encode("utf-8", "surrogatepass")


def _refuse_over(bound: int, size: int) -> None:
    if size > bound:
        raise JqCacheBoundError.over_bound("composed program text", size, bound)


def _names(calls: Iterable[str]) -> frozenset[str]:
    """The names of the ``name/arity`` ``calls``."""
    return frozenset(call.rpartition("/")[0] for call in calls)


def _spelled(definition: PreludeDef) -> str:
    return spell((*definition.definition, Token("eof", "")))


# Every library's compositions, keyed by (sources digest, program text, digest of the caller's prelude), and the defs
# of each caller's prelude, keyed by its digest; it holds at most ``JQ_COMPILED_CACHE_SOURCE_BYTES`` of program text
# and preludes, the least recently used dropped first. Made on first use and dropped on a settings reset; read and
# written by every event loop's thread, under the lock.
_compositions: LRUCache[tuple[str, ...], _Memoized] | None = None
_compositions_lock: Final = threading.Lock()


@register_settings_reset
def _drop_composition_memo() -> None:
    global _compositions
    with _compositions_lock:
        _compositions = None


def _composition_memo() -> LRUCache[tuple[str, ...], _Memoized]:
    """The composition memo, made on first use; called under ``_compositions_lock``."""
    global _compositions
    memo = _compositions
    if memo is None:
        bound = jq_settings().compiled_cache_source_bytes
        memo = _compositions = LRUCache(maxsize=bound, getsizeof=lambda entry: entry.weight)
    return memo


def _memoize(key: tuple[str, ...], value: Composition | _CallersDefs, weight: int) -> None:
    """Hold ``value``; raises :class:`JqCacheBoundError` for one heavier than the memo's bound as it now stands."""
    with _compositions_lock:
        memo = _composition_memo()
        _refuse_over(int(memo.maxsize), weight)
        memo[key] = _Memoized(value, weight)


def library_sources_digest(files: Mapping[str, str]) -> str:
    """The digest of ``files``, file id to text: each id and text, in id order, so equal sources give equal digests."""
    digest = hashlib.sha256()
    for file_id, text in sorted(files.items()):
        for part in (file_id, text):
            encoded = part.encode("utf-8", "surrogatepass")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
    return digest.hexdigest()


NO_LIBRARY: Final = JqLibrary(
    text="",
    digest=hashlib.sha256(b"").hexdigest(),
    defs=(),
    by_name={},
    files=(),
    sources_digest=library_sources_digest({}),
)
"""The empty library: every composition is of the caller's own prelude alone."""


def _composed_defs(defs: Sequence[LibraryDef]) -> tuple[ComposedDef, ...]:
    """Where each of ``defs`` sits in a prelude that opens with their texts, one after the other."""
    spans = _line_spans((definition.text for definition in defs), 1)
    return tuple(
        ComposedDef(first_line, lines, definition.file, _key(definition))
        for definition, (first_line, lines) in zip(defs, spans, strict=True)
    )


def _line_spans(texts: Iterable[str], line: int) -> Iterator[tuple[int, int]]:
    """The first line and the count of lines of each of ``texts``, one after the other from ``line``."""
    for text in texts:
        lines = text.count("\n") + 1
        yield line, lines
        line += lines


# --------------------------------------------------------------------------- #
# building                                                                      #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Candidate:
    file: str
    definition: PreludeDef
    calls: frozenset[str]

    @property
    def key(self) -> str:
        return f"{self.definition.name}/{self.definition.arity}"

    @property
    def order(self) -> tuple[str, int]:
        return self.file, self.definition.position


def build_library(files: Mapping[str, str], *, reserved_prefixes: Sequence[str] = ()) -> JqLibrary:
    """The library of ``files``, file id to jq text, each a run of top-level defs.

    The defs are ordered so each follows every library def it calls, ties broken by file id and position in the
    file. Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the file and def when a file is not
    a run of top-level defs, a def is outside the jq the library reads, a def's name begins with one of
    ``reserved_prefixes``, two defs share a name and arity, or defs call each other in a cycle.
    """
    if not files:
        return NO_LIBRARY
    candidates = [candidate for file in sorted(files) for candidate in _file_candidates(file, files[file])]
    _refuse_reserved(candidates, reserved_prefixes)
    keyed = _keyed(candidates)
    defs: list[LibraryDef] = []
    line = 1
    for candidate in _dependency_order(candidates, keyed):
        definition = candidate.definition
        text = _spelled(definition)
        defs.append(
            LibraryDef(
                name=definition.name,
                arity=definition.arity,
                file=candidate.file,
                text=text,
                calls=candidate.calls,
                line=line,
            )
        )
        line += text.count("\n") + 1
    by_name: dict[str, list[LibraryDef]] = {}
    for definition in defs:
        by_name.setdefault(definition.name, []).append(definition)
    text = "\n".join(definition.text for definition in defs)
    return JqLibrary(
        text=text,
        digest=hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
        defs=tuple(defs),
        by_name={name: tuple(rows) for name, rows in by_name.items()},
        files=tuple(sorted(files)),
        sources_digest=library_sources_digest(files),
    )


def _file_candidates(file: str, text: str) -> list[_Candidate]:
    try:
        definitions = prelude_definitions(tokenize(text))
    except UnboundedProgramError as exc:
        raise JqLibraryError(f"jq library file {file!r} is not a run of top-level defs: {exc.reason}") from exc
    candidates: list[_Candidate] = []
    for definition in definitions:
        try:
            calls = free_calls(definition.definition)
        except UnboundedProgramError as exc:
            raise JqLibraryError(
                f"jq library file {file!r}, def {definition.name}/{definition.arity}: {exc.reason} is outside "
                "the jq a library def may hold"
            ) from exc
        candidates.append(_Candidate(file, definition, calls))
    return candidates


def _refuse_reserved(candidates: Sequence[_Candidate], reserved_prefixes: Sequence[str]) -> None:
    for candidate in candidates:
        for prefix in reserved_prefixes:
            if candidate.definition.name.startswith(prefix):
                raise JqLibraryError(
                    f"jq library def {candidate.key} in {candidate.file!r}: the prefix {prefix!r} is reserved"
                )


def _keyed(candidates: Sequence[_Candidate]) -> dict[str, _Candidate]:
    keyed: dict[str, _Candidate] = {}
    for candidate in candidates:
        first = keyed.setdefault(candidate.key, candidate)
        if first is not candidate:
            raise JqLibraryError(
                f"jq library def {candidate.key} is defined twice: in {first.file!r} and in {candidate.file!r}"
            )
    return keyed


def _dependency_order(candidates: Sequence[_Candidate], keyed: Mapping[str, _Candidate]) -> list[_Candidate]:
    """``candidates`` each after every candidate it calls; refuses a cycle naming its defs."""
    callees = {candidate.key: {call for call in candidate.calls if call in keyed} for candidate in candidates}
    waiting = {key: len(calls) for key, calls in callees.items()}
    callers: dict[str, list[str]] = {key: [] for key in callees}
    for key, calls in callees.items():
        for call in calls:
            callers[call].append(key)
    ready = [(keyed[key].order, key) for key, count in waiting.items() if count == 0]
    heapq.heapify(ready)
    ordered: list[_Candidate] = []
    while ready:
        _, key = heapq.heappop(ready)
        ordered.append(keyed[key])
        for caller in callers[key]:
            waiting[caller] -= 1
            if waiting[caller] == 0:
                heapq.heappush(ready, (keyed[caller].order, caller))
    if len(ordered) < len(candidates):
        raise JqLibraryError(f"jq library defs call each other in a cycle: {_cycle(callees, waiting, keyed)}")
    return ordered


def _cycle(callees: Mapping[str, set[str]], waiting: Mapping[str, int], keyed: Mapping[str, _Candidate]) -> str:
    """One cycle among the defs left ``waiting``, spelled ``a/0 (file) -> b/0 (file) -> a/0``."""
    key = min((key for key, count in waiting.items() if count > 0), key=lambda key: keyed[key].order)
    path: list[str] = []
    while key not in path:
        path.append(key)
        key = min((call for call in callees[key] if waiting[call] > 0), key=lambda call: keyed[call].order)
    loop = path[path.index(key) :]
    return " -> ".join([*(f"{step} ({keyed[step].file!r})" for step in loop), key])


async def verify_library(library: JqLibrary) -> None:
    """Prove every def of ``library`` compiles with no variable declared: a def reads only its arguments.

    The defs are compiled in chunks of at most ``_CHUNK_DEFS`` defs, each a run of defs called once and every def
    they reach; the chunks compile side by side in compute workers, under ``JQ_TIMEOUT_SECONDS`` each, and leave
    nothing in a worker's cache. Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the file and
    def jq refuses (the first in library order), or a def reaching more than ``_CHUNK_DEFS`` defs; a chunk whose
    compile ran past ``JQ_TIMEOUT_SECONDS`` raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryProofTimeoutError`:
    the library is unproven, not refused.
    """
    if not library.defs:
        return
    for definition in library.defs:
        try:
            screen_source(JqSource(".", definition.text, ()))
        except JqCompileError as exc:
            raise _library_error(definition, str(exc)) from exc
    chunks = _verify_chunks(library)
    timeout = jq_settings().timeout_seconds
    pool = compute_pool()
    outcomes = await asyncio.gather(
        *(pool.run(check_compile_job, chunk.source(), timeout=timeout) for chunk in chunks), return_exceptions=True
    )
    for chunk, outcome in zip(chunks, outcomes, strict=True):
        if isinstance(outcome, TimeoutError):
            raise JqLibraryProofTimeoutError(
                f"jq library compile of {chunk.span()} ran past {timeout}s (JQ_TIMEOUT_SECONDS); its worker was killed"
            ) from outcome
        if isinstance(outcome, JqCompileError):
            raise JqLibraryError(f"jq library does not compile: {outcome}") from outcome
        if isinstance(outcome, BaseException):
            raise outcome


def library_proof_id(library: JqLibrary) -> str:
    """The identity of a passing :func:`verify_library` of ``library``: the installed jq engine and the text.

    A proof under one jq build says nothing about another, so two libraries share an id only when both their text and
    the engine that proves them are the same.
    """
    return f"{importlib.metadata.version('jq')}:{library.digest}"


# The most defs one verification compile holds. jq's compile time grows faster than a program's count of defs (and
# it refuses a program of more than 4095), so the library is proven in chunks of at most this many: a def reaching
# more cannot be called by a program compiled inside ``JQ_TIMEOUT_SECONDS`` on a loaded host.
_CHUNK_DEFS: Final = 1000


@dataclass(frozen=True)
class _Chunk:
    """Defs compiled together: the ``roots`` the program calls once each, and ``defs``, every def they reach."""

    roots: tuple[LibraryDef, ...]
    defs: tuple[LibraryDef, ...]
    """In library order."""

    def source(self) -> JqSource:
        """The program calling every root once, ``.`` for each argument, over the prelude of ``defs``."""
        expression = ", ".join(
            root.name if root.arity == 0 else f"{root.name}({'; '.join('.' * root.arity)})" for root in self.roots
        )
        prelude = "\n".join(definition.text for definition in self.defs)
        return JqSource(expression, prelude, (), _composed_defs(self.defs))

    def span(self) -> str:
        """The chunk named by its first and last root and its count of defs."""
        first, last = self.roots[0], self.roots[-1]
        return (
            f"the {len(self.defs)} defs reached from file {first.file!r}, def {first.name}/{first.arity} to file "
            f"{last.file!r}, def {last.name}/{last.arity}"
        )


def _verify_chunks(library: JqLibrary) -> list[_Chunk]:
    """``library``'s defs packed in library order, each the root of one chunk, with every def it reaches.

    A chunk takes the next def while its defs and the def's reached defs stay within ``_CHUNK_DEFS``. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming a def that alone reaches more.
    """
    keyed = {_key(definition): definition for definition in library.defs}
    chunks: list[_Chunk] = []
    roots: list[LibraryDef] = []
    members: set[str] = set()
    for definition in library.defs:
        added = _reached_outside(definition, members, keyed)
        if roots and len(members) + len(added) > _CHUNK_DEFS:
            chunks.append(_chunk(roots, members, keyed))
            roots, members = [], set()
            added = _reached_outside(definition, members, keyed)
        if len(added) > _CHUNK_DEFS:
            raise JqLibraryError(
                f"jq library file {definition.file!r}, def {_key(definition)} reaches {len(added)} defs, more than "
                f"the {_CHUNK_DEFS} a jq program calling it may hold"
            )
        roots.append(definition)
        members |= added
    chunks.append(_chunk(roots, members, keyed))
    return chunks


def _reached_outside(definition: LibraryDef, members: set[str], keyed: Mapping[str, LibraryDef]) -> set[str]:
    """The keys of ``definition`` and every library def it reaches that ``members``, closed under calls, lacks."""
    added: set[str] = set()
    pending = [_key(definition)]
    while pending:
        key = pending.pop()
        if key in members or key in added:
            continue
        added.add(key)
        pending.extend(call for call in keyed[key].calls if call in keyed)
    return added


def _chunk(roots: Sequence[LibraryDef], members: set[str], keyed: Mapping[str, LibraryDef]) -> _Chunk:
    defs = sorted((keyed[key] for key in members), key=lambda definition: definition.line)
    return _Chunk(tuple(roots), tuple(defs))


def _key(definition: LibraryDef) -> str:
    return f"{definition.name}/{definition.arity}"


def _library_error(definition: LibraryDef, message: str) -> JqLibraryError:
    return JqLibraryError(
        f"jq library file {definition.file!r}, def {definition.name}/{definition.arity} does not compile: {message}"
    )


# --------------------------------------------------------------------------- #
# the provider                                                                  #
# --------------------------------------------------------------------------- #


class JqLibraryProvider(Protocol):
    """Where the kit takes the current library from, and tells which library files a composition used."""

    async def current(self) -> JqLibrary:
        """The library every program composes now; raises the error of a library that does not build."""
        ...

    def note_reads(self, files: Iterable[str]) -> None:
        """Record that the work in progress used the defs of ``files``."""
        ...


class _NoLibrary:
    """The provider of a process with no library: every program composes :data:`NO_LIBRARY`."""

    async def current(self) -> JqLibrary:
        return NO_LIBRARY

    def note_reads(self, files: Iterable[str]) -> None:
        """Nothing is recorded: no composition reaches a file."""


_provider: JqLibraryProvider = _NoLibrary()
_pinned: ContextVar[JqLibrary | None] = ContextVar("jq_library_pinned", default=None)


def bind_library_provider(provider: JqLibraryProvider) -> JqLibraryProvider:
    """Make ``provider`` the one the kit asks for the library; returns the provider it replaces."""
    global _provider
    replaced, _provider = _provider, provider
    return replaced


@contextmanager
def pinned(library: JqLibrary) -> Iterator[None]:
    """Inside the block, every composition in this context uses ``library`` instead of asking the provider."""
    token = _pinned.set(library)
    try:
        yield
    finally:
        _pinned.reset(token)


async def current_library() -> JqLibrary:
    """The library this context composes with: the pinned one, else the provider's current one."""
    library = _pinned.get()
    return library if library is not None else await _provider.current()


async def compose_prelude(text: str, prelude: str) -> Composition:
    """The composition of the program ``text`` over the caller's ``prelude`` with the current library.

    The library is the pinned one, else the provider's current one; the files of the reached defs are reported to
    the provider's :meth:`~JqLibraryProvider.note_reads`.
    """
    composition = (await current_library()).compose(text, prelude)
    if composition.files:
        _provider.note_reads(composition.files)
    return composition
