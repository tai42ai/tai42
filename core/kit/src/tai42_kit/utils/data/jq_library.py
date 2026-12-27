"""The jq library: the jq functions every jq program may call by name, composed into each program that calls them.

A library is built from files of top-level defs and from functions given as texts (:func:`build_library`). It is an
index: the build compiles nothing, and a function is compiled with each program that calls it. A file or a def that
cannot be read is refused only where it is called. A program is composed in
a compute worker (:meth:`JqLibrary.compose`): the library defs it calls, and of its caller's prelude the defs it
reaches, go in front of the expression. The library comes from the bound :class:`JqLibraryProvider`
(:func:`bind_library_provider`), or from the library :func:`pinned` in the current context.
"""

from __future__ import annotations

import hashlib
import heapq
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from typing import Final, Protocol

from tai42_contract.jq_library import FunctionText

from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.free_calls import SYNTAX_CALLED_NAMES, free_calls
from tai42_kit.utils.data.jq_reads.prelude_defs import PreludeDef, ReadDefs, prelude_definitions, reach, read_defs
from tai42_kit.utils.data.jq_reads.tokens import Token, spell, tokenize
from tai42_kit.utils.data.jq_worker import ComposedDef, PlacedDef, library_lines

__all__ = [
    "NO_LIBRARY",
    "Composition",
    "JqLibrary",
    "JqLibraryProvider",
    "LibraryDef",
    "bind_library_provider",
    "build_library",
    "current_library",
    "joined_digest",
    "note_library_reads",
    "pinned",
    "sources_digest",
]

# Every name a program the reader cannot read may call a library def by.
_IDENTIFIER: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# What the reader raises for a text it cannot read.
_UNREADABLE: Final = (UnboundedProgramError, RecursionError)


@dataclass(frozen=True)
class LibraryDef:
    """One def of the library."""

    name: str
    arity: int
    source: str
    """The id of the file that defines it, or its :attr:`~tai42_contract.jq_library.FunctionText.source`."""
    text: str
    """Its jq text, ``def`` to ``;``."""
    position: int
    """Its place in the library, ``0`` for the first."""

    @property
    def key(self) -> str:
        """Its ``name/arity``."""
        return f"{self.name}/{self.arity}"

    @cached_property
    def read(self) -> ReadDefs:
        """Its text, read once and held as long as the def is.

        Raises one of ``_UNREADABLE`` for a text that cannot be read.
        """
        return read_defs(self.text)


@dataclass(frozen=True)
class Composition:
    """A program's prelude: the library defs it calls in front of what it needs of the caller's own prelude."""

    prelude: str
    library: tuple[ComposedDef, ...]
    """The library defs, in prelude order, where each sits in ``prelude``."""
    own: tuple[PlacedDef, ...] = ()
    """The defs of the caller's prelude that follow them; empty where that prelude is kept whole."""

    files: frozenset[str] = frozenset()
    """The ids of the library files whose defs it carries."""
    defs: tuple[LibraryDef, ...] = ()
    """The defs of ``library``, as the jq library holds them."""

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


@dataclass(frozen=True, eq=False)
class JqLibrary:
    """A built library: the defs of its files, each after every one of them it calls, then its functions."""

    defs: tuple[LibraryDef, ...]
    by_name: Mapping[str, tuple[LibraryDef, ...]]
    """The defs of each name, over every arity, in library order."""
    files: tuple[str, ...]
    """The ids of the files the library was built from, sorted."""
    digest: str
    """The digest of what it was built from: equal sources give equal digests."""
    unread: Mapping[str, str] = field(default_factory=dict)
    """Each file that is not a run of top-level defs, by id, with the refusal of it: the library has no def of it."""

    def defines(self, name: str, arity: int) -> bool:
        """Whether the library has the function ``name`` of ``arity`` arguments."""
        return any(definition.arity == arity for definition in self.by_name.get(name, ()))

    def with_functions(self, functions: Sequence[FunctionText]) -> JqLibrary:
        """This library with ``functions`` after its own, listed as given: their texts are not read.

        The defs already in it may call them, and they each other in any order. Raises
        :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming both owners when one has the name and arity of
        another or of a def of the library.
        """
        if not functions:
            return self
        owners = {one.key: self._owner(one) for given in functions for one in self.by_name.get(given.name, ())}
        _refuse_twice(owners, ((one.key, one.source) for one in functions))
        added = [
            LibraryDef(one.name, one.arity, one.source, one.text, position)
            for position, one in enumerate(functions, len(self.defs))
        ]
        return replace(
            self,
            defs=(*self.defs, *added),
            by_name=_by_name(added, self.by_name),
            digest=joined_digest(self.digest, functions),
        )

    def compose(self, text: str, prelude: str) -> Composition:
        """The prelude of the program ``text``: the library defs it calls, then the defs of ``prelude`` it reaches.

        A def of ``prelude`` is reached by a call ``text`` makes and, transitively, by a call of a reached def; one of
        a function jq's own syntax calls is always kept. A library def is reached by a call of ``text``, of a kept
        prelude def or of a reached library def. A call reaches the defs of its name over every arity. A program the
        reader cannot read composes the defs its names reach, its prelude whole: never fewer defs than jq resolves.
        Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` for a reached function that cannot be read, and
        for reached defs that call each other in a cycle.

        The program is read whole, holding the GIL: it runs in a compute worker.
        """
        if not self.defs and not prelude:
            return Composition("", ())
        try:
            return self._composed_by_calls(text, prelude)
        except _UNREADABLE:
            return self._composed_by_names(text, prelude)

    def unread_def(self, name: str, arity: int) -> str | None:
        """Why the text of the library's def ``name`` of ``arity`` cannot be read; ``None`` for one that is read."""
        definition = next(one for one in self.by_name[name] if one.arity == arity)
        try:
            _ = definition.read
        except _UNREADABLE as exc:
            return str(exc)
        return None

    def groups(self, files: Set[str], most: int) -> list[list[LibraryDef]]:
        """The defs of ``files`` in library order, in runs that each reach at most ``most`` names of the library.

        A def that alone reaches more is a run of its own. Every def reached is read, holding the GIL: it runs in a
        compute worker.
        """
        groups: list[list[LibraryDef]] = []
        reached: set[str] = set()
        for one in self.defs:
            if one.source not in files:
                continue
            added = self._reached_beyond(one, reached)
            if not groups or len(reached) + len(added) > most:
                groups.append([])
                reached = set()
                added = self._reached_beyond(one, reached)
            groups[-1].append(one)
            reached |= added
        return groups

    def _reached_beyond(self, definition: LibraryDef, known: Set[str]) -> set[str]:
        """The library names ``definition`` reaches, its own among them, that ``known``, closed under calls, lacks."""
        added: set[str] = set()
        pending = [definition.name]
        while pending:
            name = pending.pop()
            if name in known or name in added or name not in self.by_name:
                continue
            added.add(name)
            for one in self.by_name[name]:
                pending.extend(_names(_readable_calls(one)))
        return added

    def _composed_by_names(self, text: str, prelude: str) -> Composition:
        """The composition by every identifier the program and its prelude hold, that prelude whole."""
        if not self.defs:
            return Composition(prelude, ())
        names = {*_IDENTIFIER.findall(text), *_IDENTIFIER.findall(prelude)}
        return self._composition(names, prelude)

    def _composed_by_calls(self, text: str, prelude: str) -> Composition:
        """The composition by the calls the program and the kept defs of its prelude make.

        Raises one of ``_UNREADABLE`` for a text or a prelude the reader cannot read.
        """
        called = _names(free_calls(tokenize(text)))
        own = sorted(
            reach(called | SYNTAX_CALLED_NAMES, _callers_defs(prelude), lambda definition: definition.calls),
            key=lambda definition: definition.position,
        )
        composition = self._composition(
            called.union(*(definition.calls for definition in own)), "\n".join(definition.text for definition in own)
        )
        placed = tuple(
            PlacedDef(first_line, lines, f"{definition.name}/{definition.arity}")
            for definition, (first_line, lines) in zip(
                own, _line_spans((definition.text for definition in own), composition.library_lines + 1), strict=True
            )
        )
        return replace(composition, own=placed)

    def _composition(self, names: Set[str], own_prelude: str) -> Composition:
        """The library defs ``names`` reach, each after every one of them it calls, in front of ``own_prelude``."""
        reached = {
            definition.key: definition
            for definition in reach(names & self.by_name.keys(), self.by_name, lambda one: _names(self._calls(one)))
        }
        order = _dependency_order(
            {key: self._calls(definition) for key, definition in reached.items()},
            {key: definition.position for key, definition in reached.items()},
            {key: self._owner(definition) for key, definition in reached.items()},
        )
        defs = [reached[key] for key in order]
        spans = _line_spans((definition.text for definition in defs), 1)
        return Composition(
            "".join(f"{definition.text}\n" for definition in defs) + own_prelude,
            tuple(
                ComposedDef(first_line, lines, self._place(definition), definition.key)
                for definition, (first_line, lines) in zip(defs, spans, strict=True)
            ),
            defs=tuple(defs),
            files=frozenset(definition.source for definition in defs).intersection(self.files),
        )

    def _calls(self, definition: LibraryDef) -> frozenset[str]:
        try:
            return definition.read.calls
        except _UNREADABLE as exc:
            raise JqLibraryError(
                f"calls {definition.key} of {self._place(definition)}, which cannot be read: {exc}"
            ) from exc

    def _owner(self, definition: LibraryDef) -> str:
        return repr(definition.source) if definition.source in self.files else definition.source

    def _place(self, definition: LibraryDef) -> str:
        owner = self._owner(definition)
        return f"jq library file {owner}" if definition.source in self.files else owner


def _readable_calls(definition: LibraryDef) -> frozenset[str]:
    """The calls of ``definition``; none for one that cannot be read, which no program that calls it compiles with."""
    try:
        return definition.read.calls
    except _UNREADABLE:
        return frozenset()


@lru_cache(maxsize=64)
def _callers_defs(prelude: str) -> _CallersDefs:
    """The defs of a caller's ``prelude``, split once for all the programs that carry it.

    Raises one of ``_UNREADABLE`` for a prelude the reader cannot read.
    """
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
    return {name: tuple(defs) for name, defs in gathered.items()}


def _names(calls: Iterable[str]) -> frozenset[str]:
    """The names of the ``name/arity`` ``calls``."""
    return frozenset(call.rpartition("/")[0] for call in calls)


def _spelled(definition: PreludeDef) -> str:
    return spell((*definition.definition, Token("eof", "")))


def joined_digest(library_digest: str, functions: Iterable[FunctionText]) -> str:
    """The digest of the library ``library_digest`` names with ``functions``, in any order; its own with none."""
    joined = sorted((one.source, one.name, str(one.arity), one.text) for one in functions)
    return sources_digest([(library_digest,), *joined]) if joined else library_digest


def sources_digest(sources: Iterable[tuple[str, ...]]) -> str:
    """The digest of ``sources``, each its parts, in order.

    sha256 over each part's length and bytes, so no two runs of sources share a digest by concatenation. Any ``str``
    hashes, a lone surrogate included: whether the text is valid is the compile's to say.
    """
    digest = hashlib.sha256()
    for source in sources:
        for part in (str(len(source)), *source):
            encoded = part.encode("utf-8", "surrogatepass")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
    return digest.hexdigest()


NO_LIBRARY: Final = JqLibrary(defs=(), by_name={}, files=(), digest=sources_digest(()))
"""The empty library: every composition is of the caller's own prelude alone."""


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


def build_library(
    files: Mapping[str, str], functions: Sequence[FunctionText] = (), *, reserved_prefixes: Sequence[str] = ()
) -> JqLibrary:
    """The library of ``files``, file id to jq text, each a run of top-level defs, and of ``functions``.

    The defs of the files are ordered so each follows every one of them it calls, ties broken by file id and position
    in the file. The functions follow, listed as given: their texts are not read. A file that is not a run of
    top-level defs gives no def (:attr:`JqLibrary.unread`), and a def whose calls cannot be read is listed as its text.
    Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the file and def when a file's def has a name
    that begins with one of ``reserved_prefixes``, or defs of files call each other in a cycle; and naming both owners
    when two defs share a name and arity.
    """
    if not files:
        return NO_LIBRARY.with_functions(functions)
    candidates: list[_Candidate] = []
    unread: dict[str, str] = {}
    for file in sorted(files):
        try:
            candidates += _file_candidates(file, files[file])
        except _UNREADABLE as exc:
            unread[file] = f"jq library file {file!r} is not a run of top-level defs: {exc}"
    _refuse_reserved(candidates, reserved_prefixes)
    _refuse_twice({}, ((candidate.key, repr(candidate.file)) for candidate in candidates))
    keyed = {candidate.key: candidate for candidate in candidates}
    order = _dependency_order(
        {key: candidate.calls for key, candidate in keyed.items()},
        {key: candidate.order for key, candidate in keyed.items()},
        {key: repr(candidate.file) for key, candidate in keyed.items()},
    )
    defs = tuple(
        LibraryDef(one.definition.name, one.definition.arity, one.file, _spelled(one.definition), position)
        for position, one in enumerate(keyed[key] for key in order)
    )
    return JqLibrary(
        defs=defs,
        by_name=_by_name(defs, {}),
        files=tuple(sorted(files)),
        digest=sources_digest(sorted(files.items())),
        unread=unread,
    ).with_functions(functions)


def _by_name(
    defs: Iterable[LibraryDef], earlier: Mapping[str, tuple[LibraryDef, ...]]
) -> dict[str, tuple[LibraryDef, ...]]:
    """The defs of each name: those of ``earlier``, then ``defs`` in their order."""
    rows: dict[str, list[LibraryDef]] = {}
    for one in defs:
        rows.setdefault(one.name, []).append(one)
    return {**earlier, **{name: (*earlier.get(name, ()), *added) for name, added in rows.items()}}


def _file_candidates(file: str, text: str) -> list[_Candidate]:
    """The defs of the file ``file``; raises one of ``_UNREADABLE`` for a text that is not a run of top-level defs."""
    return [_Candidate(file, one, _calls_to_order_by(one)) for one in prelude_definitions(tokenize(text))]


def _calls_to_order_by(definition: PreludeDef) -> frozenset[str]:
    """The calls of ``definition``; none where they cannot be read, which refuses each program that calls it."""
    try:
        return free_calls(definition.definition)
    except _UNREADABLE:
        return frozenset()


def _refuse_reserved(candidates: Sequence[_Candidate], reserved_prefixes: Sequence[str]) -> None:
    for candidate in candidates:
        for prefix in reserved_prefixes:
            if candidate.definition.name.startswith(prefix):
                raise JqLibraryError(
                    f"jq library def {candidate.key} in {candidate.file!r}: the prefix {prefix!r} is reserved"
                )


def _refuse_twice(owners: dict[str, str], added: Iterable[tuple[str, str]]) -> None:
    """Add each def of ``added``, its ``name/arity`` and owner, to ``owners``; refuse one that is there."""
    for key, owner in added:
        if key in owners:
            raise JqLibraryError(f"jq library def {key} is defined twice: in {owners[key]} and in {owner}")
        owners[key] = owner


def _dependency_order[O: (int, tuple[str, int])](
    calls: Mapping[str, Set[str]], order: Mapping[str, O], owners: Mapping[str, str]
) -> list[str]:
    """The defs, by ``name/arity``, each after every one of them it calls, ties broken by ``order``.

    Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` for a cycle, naming its defs and their ``owners``.
    """
    callees = {key: called & calls.keys() for key, called in calls.items()}
    waiting = {key: len(called) for key, called in callees.items()}
    callers: dict[str, list[str]] = {key: [] for key in callees}
    for key, called in callees.items():
        for call in called:
            callers[call].append(key)
    ready = [(order[key], key) for key, count in waiting.items() if count == 0]
    heapq.heapify(ready)
    ordered: list[str] = []
    while ready:
        _, key = heapq.heappop(ready)
        ordered.append(key)
        for caller in callers[key]:
            waiting[caller] -= 1
            if waiting[caller] == 0:
                heapq.heappush(ready, (order[caller], caller))
    if len(ordered) < len(calls):
        loop = _cycle(callees, {key for key, count in waiting.items() if count > 0}, order)
        spelled = " -> ".join([*(f"{key} ({owners[key]})" for key in loop), loop[0]])
        raise JqLibraryError(f"jq library defs call each other in a cycle: {spelled}")
    return ordered


def _cycle[O: (int, tuple[str, int])](
    callees: Mapping[str, Set[str]], waiting: Set[str], order: Mapping[str, O]
) -> list[str]:
    """The defs of one cycle among those left ``waiting``, each calling the next and the last the first."""
    key = min(waiting, key=lambda one: order[one])
    path: list[str] = []
    while key not in path:
        path.append(key)
        key = min(callees[key] & waiting, key=lambda one: order[one])
    return path[path.index(key) :]


# --------------------------------------------------------------------------- #
# the provider                                                                  #
# --------------------------------------------------------------------------- #


class JqLibraryProvider(Protocol):
    """Where the kit takes the current library from, and tells which library files a composition used."""

    async def current(self) -> JqLibrary:
        """The library every program is composed with now; raises the error of a library that does not build."""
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


def note_library_reads(files: Iterable[str]) -> None:
    """Report the library ``files`` whose defs a program carried to the provider's ``note_reads``."""
    if files:
        _provider.note_reads(files)
