"""The jq library: the jq functions every jq program may call by name, composed into each program that calls them.

A library is built from files of top-level defs and from functions given as texts (:func:`build_library`). It is an
index: the build compiles nothing, and a function is compiled with each program that calls it. A file or a def that
cannot be read is refused only where it is called. A program is composed in
a compute worker (:meth:`JqLibrary.compose`): the library defs it calls, and of its caller's prelude the defs it
reaches, go in front of the expression. The values a function given as a text carries go with each program that
reaches it, for the compile to bind.

A program composes in a principal's view of the library (:meth:`JqLibrary.view_of`), the one its door bound
(:mod:`~tai42_kit.utils.data.jq_library_provider`). A call of the program is read in that view, and a call of a def in
the view of that def's owner.
"""

from __future__ import annotations

import hashlib
import heapq
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from typing import Any, Final

from tai42_contract.jq_library import FunctionText, canonical_json, digest_of_values

from tai42_kit.utils.data.jq_errors import JqCompileError, JqLibraryError, JqLibraryFileError
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.free_calls import SYNTAX_CALLED_NAMES, free_calls, jq_builtins
from tai42_kit.utils.data.jq_reads.prelude_defs import PreludeDef, ReadDefs, prelude_definitions, reach, read_defs
from tai42_kit.utils.data.jq_reads.tokens import VARIABLE_RE, Token, spell, tokenize
from tai42_kit.utils.data.jq_worker import ComposedDef, PlacedDef, library_lines

__all__ = [
    "NO_LIBRARY",
    "Composition",
    "JqLibrary",
    "LibraryDef",
    "build_library",
    "joined_digest",
    "refuse_reserved_variables",
    "sources_digest",
    "spelled_files",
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
    owner: str | None = None
    """The principal whose view its calls are read in; ``None`` for the view it is composed in."""
    values: Mapping[str, Any] = field(default_factory=dict, compare=False)
    """The JSON values its text reads as ``$name``, by name; a file's def has none."""
    values_digest: str = digest_of_values({})
    """The digest of ``values``, which two equal defs share."""
    ungiven: frozenset[str] = frozenset()
    """The names under a reserved prefix of the library its text spells as ``$name`` that ``values`` does not give."""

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
    values: Mapping[str, Any] = field(default_factory=dict)
    """The values of ``defs``, by name, which the program's compile binds."""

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
    calls: frozenset[str]
    """Every ``name/arity`` it calls free."""

    @property
    def key(self) -> str:
        """Its ``name/arity``."""
        return f"{self.name}/{self.arity}"


type _CallersDefs = Mapping[str, tuple[_CallersDef, ...]]
"""The defs of a caller's prelude by name, in prelude order."""


@dataclass(frozen=True, eq=False)
class JqLibrary:
    """A built library: the defs of its files, each after every one of them it calls, then its functions.

    A principal's view of it (:meth:`view_of`) lists every def of it too: a def outside the view is one no program
    composed in the view may call, and one a def the program reaches may.
    """

    defs: tuple[LibraryDef, ...]
    by_name: Mapping[str, tuple[LibraryDef, ...]]
    """The defs of each name, over every arity, in library order."""
    files: tuple[str, ...]
    """The ids of the files the library was built from, sorted."""
    digest: str
    """The digest of what it was built from, and of the principal of a view: equal sources give equal digests."""
    unread: Mapping[str, str] = field(default_factory=dict)
    """Each file that is not a run of top-level defs, by id, with the reason of its refusal: the library has no def of
    it."""
    readers: Mapping[str, Set[str] | None] | None = None
    """The principals in whose view the defs of each source are, ``None`` for every principal's; no mapping where the
    library has one view, of every def."""
    whole: JqLibrary | None = field(default=None, repr=False)
    """The library this is a view of; ``None`` for the library itself."""
    reserved_prefixes: tuple[str, ...] = ()
    """What the names of the values of functions begin with: a program that names such a variable is refused, and so is
    one that reaches a def naming one its own values do not give."""
    principal: str | None = None
    """The principal whose view this is; ``None`` for the library itself, where a program may call every def."""

    def view_of(self, principal: str) -> JqLibrary:
        """The library as the programs of ``principal`` compose with it; itself where it has one view."""
        if self.readers is None:
            return self
        whole = self.whole or self
        digest = sources_digest([(whole.digest,), ("view", principal)])
        return replace(whole, digest=digest, whole=whole, principal=principal)

    def defines(self, name: str, arity: int) -> bool:
        """Whether a program may call the function ``name`` of ``arity`` arguments: one there is, in this view."""
        definition = self._def(name, arity)
        return definition is not None and self._sees(self.principal, definition)

    def _def(self, name: str, arity: int) -> LibraryDef | None:
        return next((one for one in self.by_name.get(name, ()) if one.arity == arity), None)

    def _own_def(self, name: str, arity: int) -> LibraryDef:
        definition = self._def(name, arity)
        if definition is None:
            raise KeyError(f"{name}/{arity}")
        return definition

    def _sees(self, principal: str | None, definition: LibraryDef) -> bool:
        """Whether ``definition`` is in the view of ``principal``, ``None`` seeing every def."""
        if self.readers is None or principal is None:
            return True
        readers = self.readers[definition.source]
        return readers is None or principal in readers

    def with_functions(self, functions: Sequence[FunctionText]) -> JqLibrary:
        """This library with ``functions`` after its own, listed as given.

        Of their texts only the names under :attr:`reserved_prefixes` are read: one that names a variable so, in a
        string or a comment too, that its values do not give refuses each program that reaches it (:meth:`compose`). A
        fault of a text refuses those programs alone, never the library.

        The defs already in it may call them, and they each other in any order. One of a source :attr:`readers` does
        not name is in every view. Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming both owners
        when one has the name and arity of another, of a def of the library or of a function jq defines; and naming both
        sources when two functions give a value of one name with unequal content. Raises ``TypeError`` for a value that
        is no JSON.
        """
        if not functions:
            return self
        if self.whole is not None and self.principal is not None:
            return self.whole.with_functions(functions).view_of(self.principal)
        owners = {one.key: self._owner(one) for given in functions for one in self.by_name.get(given.name, ())}
        _refuse_twice(owners, ((one.key, one.source) for one in functions))
        added = [
            LibraryDef(
                one.name,
                one.arity,
                one.source,
                one.text,
                position,
                one.owner,
                one.values,
                one.values_digest,
                _reserved_variables(one.text, self.reserved_prefixes) - one.values.keys(),
            )
            for position, one in enumerate(functions, len(self.defs))
        ]
        defs = (*self.defs, *added)
        _refuse_unequal_values(defs)
        return replace(
            self,
            defs=defs,
            by_name=_by_name(added, self.by_name),
            digest=joined_digest(self.digest, functions),
            readers=None if self.readers is None else {**{one.source: None for one in added}, **self.readers},
        )

    def compose(self, text: str, prelude: str) -> Composition:
        """The prelude of the program ``text``: the library defs it calls, then the defs of ``prelude`` it reaches.

        A def of ``prelude`` is reached by a call ``text`` makes and, transitively, by a call of a reached def; one of
        a function jq's own syntax calls is always kept. A library def is reached by a call of ``text``, of a kept
        prelude def or of a reached library def, where no def of the prelude answers that call. A program the reader
        cannot read composes the defs of this view its names reach, its prelude whole.

        A call of ``text`` or of ``prelude`` to a def outside this view, and a call of a reached def to one outside
        the view of its owner, raise :class:`~tai42_kit.utils.data.jq_errors.JqCompileError`; a def's call of one of
        its own source is asked of no view. A program the reader cannot read is refused so for a name of it that a
        composed def outside this view bears.

        A ``text`` or a ``prelude`` that names a variable under one of :attr:`reserved_prefixes` raises
        :class:`~tai42_kit.utils.data.jq_errors.JqCompileError`, and so does a program that reaches a def naming one its
        own values do not give, the error naming the def and where it is from. A name inside a string or a comment
        counts, as it does for ``$__in``; a file's def is held without its comments. The values of every reached
        function are the composition's, bound to the whole program: one of a name under no such prefix is read by the
        program and by each of its defs.

        Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` for a reached function that cannot be read, and
        for reached defs that call each other in a cycle.

        The program is read whole, holding the GIL: it runs in a compute worker.
        """
        refuse_reserved_variables(f"{prelude}\n{text}", self.reserved_prefixes)
        if not self.defs and not prelude:
            return Composition("", ())
        try:
            return self._composed_by_calls(text, prelude)
        except _UNREADABLE:
            return self._composed_by_names(text, prelude)

    def unread_def(self, name: str, arity: int) -> str | None:
        """Why the text of the library's def ``name`` of ``arity`` cannot be read; ``None`` for one that is read."""
        definition = self._own_def(name, arity)
        try:
            _ = definition.read
        except _UNREADABLE as exc:
            return str(exc)
        return None

    def undefined_call(self, name: str, arity: int) -> str | None:
        """The first ``name/arity`` the library's def ``name`` of ``arity`` calls that is not defined for it.

        ``None`` where each is: a def of its own source, one in the view its calls are read in, or a function of jq's.
        The def is one that is read.
        """
        definition = self._own_def(name, arity)
        for call in sorted(definition.read.calls - jq_builtins()):
            try:
                if not self._called({call}, definition):
                    return call
            except JqCompileError:
                return call
        return None

    def callers(self, files: Set[str]) -> dict[str, list[tuple[str, str]]]:
        """Who calls the defs of each of ``files``: each other file, and the ``name/arity`` a def of it calls.

        In library order, each once; a file no other calls is absent, and a def whose calls cannot be read calls
        none. Every def is read, holding the GIL: it runs in a compute worker.
        """
        found: dict[str, dict[tuple[str, str], None]] = {}
        for caller in self.defs:
            if caller.source not in self.files:
                continue
            for call in sorted(_readable_calls(caller)):
                name, _, arity = call.rpartition("/")
                called = self._def(name, int(arity))
                if called is not None and called.source in files and called.source != caller.source:
                    found.setdefault(called.source, {})[(caller.source, call)] = None
        return {file: list(calls) for file, calls in found.items()}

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
        names = {*_IDENTIFIER.findall(text), *_IDENTIFIER.findall(prelude)} & self.by_name.keys()
        named = [one for name in names for one in self.by_name[name]]
        composition = self._composition([one for one in named if self._sees(self.principal, one)], prelude)
        for one in composition.defs:
            if one.name in names and not self._sees(self.principal, one):
                raise JqCompileError(f"{one.key} is not defined")
        return composition

    def _composed_by_calls(self, text: str, prelude: str) -> Composition:
        """The composition by the calls the program and the kept defs of its prelude make.

        Raises one of ``_UNREADABLE`` for a text or a prelude the reader cannot read.
        """
        called = free_calls(tokenize(text))
        own = sorted(
            reach(
                _names(called) | SYNTAX_CALLED_NAMES,
                _callers_defs(prelude),
                lambda definition: _names(definition.calls),
            ),
            key=lambda definition: definition.position,
        )
        composition = self._composition(
            self._called(_calls_past(own, called)), "\n".join(definition.text for definition in own)
        )
        placed = tuple(
            PlacedDef(first_line, lines, definition.key)
            for definition, (first_line, lines) in zip(
                own, _line_spans((definition.text for definition in own), composition.library_lines + 1), strict=True
            )
        )
        return replace(composition, own=placed)

    def _composition(self, called: Iterable[LibraryDef], own_prelude: str) -> Composition:
        """The defs ``called`` reach, each after every one of them it calls, in front of ``own_prelude``."""
        reached: dict[str, LibraryDef] = {}
        pending = list(called)
        while pending:
            definition = pending.pop()
            if definition.key not in reached:
                reached[definition.key] = definition
                pending.extend(self._called(self._calls(definition), definition))
        order = _dependency_order(
            {key: self._calls(definition) for key, definition in reached.items()},
            {key: definition.position for key, definition in reached.items()},
            {key: self._owner(definition) for key, definition in reached.items()},
        )
        defs = [reached[key] for key in order]
        for definition in defs:
            self._refuse_ungiven(definition)
        spans = _line_spans((definition.text for definition in defs), 1)
        return Composition(
            "".join(f"{definition.text}\n" for definition in defs) + own_prelude,
            tuple(
                ComposedDef(first_line, lines, self._place(definition), definition.key)
                for definition, (first_line, lines) in zip(defs, spans, strict=True)
            ),
            defs=tuple(defs),
            values={name: value for definition in defs for name, value in definition.values.items()},
            files=frozenset(definition.source for definition in defs).intersection(self.files),
        )

    def _refuse_ungiven(self, definition: LibraryDef) -> None:
        """Refuse the reached ``definition`` for a variable under a reserved prefix that its values do not give."""
        if definition.ungiven:
            name = min(definition.ungiven)
            prefix = next(one for one in self.reserved_prefixes if name.startswith(one))
            raise JqCompileError(
                f"jq library def {definition.key} in {self._owner(definition)} names ${name}: the prefix {prefix!r} is "
                "reserved for the values of library functions"
            )

    def _called(self, calls: Set[str], caller: LibraryDef | None = None) -> list[LibraryDef]:
        """The library's defs among ``calls``, each a ``name/arity`` ``caller`` calls, or the program with none.

        Raises :class:`~tai42_kit.utils.data.jq_errors.JqCompileError` for one outside the view the caller's calls are
        read in; a caller's call of a def of its own source is asked of no view.
        """
        principal = self.principal if caller is None or caller.owner is None else caller.owner
        found: list[LibraryDef] = []
        for call in sorted(calls):
            name, _, arity = call.rpartition("/")
            definition = self._def(name, int(arity))
            if definition is None:
                continue
            of_one_source = caller is not None and caller.source == definition.source
            if not of_one_source and not self._sees(principal, definition):
                where = "" if caller is None else f" at {self._place(caller)}, def {caller.key}"
                raise JqCompileError(f"{call} is not defined{where}")
            found.append(definition)
        return found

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
            calls=free_calls(definition.definition),
        )
        gathered.setdefault(held.name, []).append(held)
    return {name: tuple(defs) for name, defs in gathered.items()}


def _calls_past(own: Sequence[_CallersDef], called: Set[str]) -> set[str]:
    """The calls no def of a prelude answers: of ``own``, its defs in order, and ``called``, the program's after it.

    A def answers the calls written after it.
    """
    answered: set[str] = set()
    calls: set[str] = set()
    for definition in own:
        calls |= definition.calls - answered
        answered.add(definition.key)
    return calls | (called - answered)


def _names(calls: Iterable[str]) -> frozenset[str]:
    """The names of the ``name/arity`` ``calls``."""
    return frozenset(call.rpartition("/")[0] for call in calls)


def _spelled(definition: PreludeDef) -> str:
    return spell((*definition.definition, Token("eof", "")))


def joined_digest(library_digest: str, functions: Iterable[FunctionText]) -> str:
    """The digest of the library ``library_digest`` names with ``functions``, in any order; its own with none.

    Raises ``TypeError`` for a function's value that is no JSON.
    """
    joined = sorted(
        (
            one.source,
            one.name,
            str(one.arity),
            one.text,
            *(() if one.owner is None else (one.owner,)),
            one.values_digest,
        )
        for one in functions
    )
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
    files: Mapping[str, str],
    functions: Sequence[FunctionText] = (),
    *,
    reserved_prefixes: Sequence[str] = (),
    owners: Mapping[str, str | None] | None = None,
    readers: Mapping[str, Set[str] | None] | None = None,
) -> JqLibrary:
    """The library of ``files``, file id to jq text, each a run of top-level defs, and of ``functions``.

    The defs of the files are ordered so each follows every one of them it calls, ties broken by file id and position
    in the file. The functions follow, as :meth:`JqLibrary.with_functions` lists them. A file that is not a run of
    top-level defs gives no def (:attr:`JqLibrary.unread`), and a def whose calls cannot be read is listed as its text.
    A variable under one of ``reserved_prefixes`` is a function's value: a def, of a file or a function, that names one
    its values do not give refuses each program that reaches it, and nothing else.

    ``readers`` gives the principals in whose view the defs of each file, by its id, and of each function, by its
    source, are, ``None`` for every principal's; ``owners`` the principal whose text each file is, a function naming
    its own, ``None`` for a file whose calls are read in the view they are composed in. The two are given together, for
    every source, or the library has one view, of every def.

    Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the file and def when a file's def has a name
    that begins with one of ``reserved_prefixes``, or defs of files call each other in a cycle; and
    naming both owners when two defs share a name and arity, or a def and a function jq defines do. The ``functions``
    are refused as :meth:`JqLibrary.with_functions` refuses them.
    """
    if (owners is None) != (readers is None):
        raise ValueError("build_library takes owners and readers together")
    owned = {} if owners is None else {file: owners[file] for file in files}
    if readers is not None:
        readers = {source: readers[source] for source in sorted({*files, *(one.source for one in functions)})}
    if not files and readers is None:
        if not reserved_prefixes:
            return NO_LIBRARY.with_functions(functions)
        digest = sources_digest(_reserved_parts(reserved_prefixes))
        return replace(NO_LIBRARY, digest=digest, reserved_prefixes=tuple(reserved_prefixes)).with_functions(functions)
    candidates: list[_Candidate] = []
    unread: dict[str, str] = {}
    for file in sorted(files):
        try:
            candidates += _file_candidates(file, files[file])
        except _UNREADABLE as exc:
            unread[file] = _no_run_of_defs(exc)
    _refuse_reserved(candidates, reserved_prefixes)
    _refuse_twice({}, ((candidate.key, repr(candidate.file)) for candidate in candidates))
    keyed = {candidate.key: candidate for candidate in candidates}
    order = _dependency_order(
        {key: candidate.calls for key, candidate in keyed.items()},
        {key: candidate.order for key, candidate in keyed.items()},
        {key: repr(candidate.file) for key, candidate in keyed.items()},
    )
    texts = {key: _spelled(candidate.definition) for key, candidate in keyed.items()}
    defs = tuple(
        LibraryDef(
            keyed[key].definition.name,
            keyed[key].definition.arity,
            keyed[key].file,
            texts[key],
            position,
            owned.get(keyed[key].file),
            ungiven=_reserved_variables(texts[key], tuple(reserved_prefixes)),
        )
        for position, key in enumerate(order)
    )
    return JqLibrary(
        defs=defs,
        by_name=_by_name(defs, {}),
        files=tuple(sorted(files)),
        digest=sources_digest(
            [*sorted(files.items()), *_ownership_parts(owned, readers), *_reserved_parts(reserved_prefixes)]
        ),
        unread=unread,
        readers=readers,
        reserved_prefixes=tuple(reserved_prefixes),
    ).with_functions(functions)


def _ownership_parts(
    owners: Mapping[str, str | None], readers: Mapping[str, Set[str] | None] | None
) -> Iterator[tuple[str, ...]]:
    """What a library's digest covers of its ownership, each a run of three parts or more, as no file's is."""
    for file in sorted(owners):
        owner = owners[file]
        yield ("composed by", file, "") if owner is None else ("owner", file, owner)
    for source, principals in (readers or {}).items():
        yield ("in every view", source, "") if principals is None else ("in view of", source, "", *sorted(principals))


def _reserved_parts(prefixes: Sequence[str]) -> list[tuple[str, ...]]:
    """What a library's digest covers of its reserved ``prefixes``, each a run of three parts, as no file's is."""
    return [("reserved prefix", prefix, "") for prefix in sorted(prefixes)]


def spelled_files(files: Mapping[str, str]) -> dict[str, str]:
    """Each text of ``files``, by file id, from its first def on as typed, its comments gone.

    Raises :class:`~tai42_kit.utils.data.jq_errors.JqLibraryFileError` for the first file that is not a run of
    top-level defs. The texts are read whole, holding the GIL: it runs in a compute worker.
    """
    spelled: dict[str, str] = {}
    for file, text in files.items():
        try:
            tokens = tokenize(text)
            prelude_definitions(tokens)
        except _UNREADABLE as exc:
            raise JqLibraryFileError(file, _no_run_of_defs(exc)) from exc
        spelled[file] = spell(tokens)
    return spelled


def _no_run_of_defs(exc: Exception) -> str:
    return f" is not a run of top-level defs: {exc}"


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


def _reserved_variables(text: str, reserved_prefixes: tuple[str, ...]) -> frozenset[str]:
    """The names under one of ``reserved_prefixes`` that ``text`` spells as ``$name``, in strings and comments too."""
    if not reserved_prefixes:
        return frozenset()
    return frozenset(name for name in VARIABLE_RE.findall(text) if name.startswith(reserved_prefixes))


def refuse_reserved_variables(text: str, reserved_prefixes: tuple[str, ...]) -> None:
    """Refuse the program ``text`` for a variable it names under one of ``reserved_prefixes``.

    A name in a string or a comment counts. Raises :class:`~tai42_kit.utils.data.jq_errors.JqCompileError`.
    """
    named = _reserved_variables(text, reserved_prefixes)
    if named:
        raise JqCompileError(f"jq: ${min(named)} is a library function's value; a program cannot name it")


def _refuse_twice(owners: dict[str, str], added: Iterable[tuple[str, str]]) -> None:
    """Add each def of ``added``, its ``name/arity`` and owner, to ``owners``; refuse one there or that jq defines."""
    for key, owner in added:
        held = "jq's builtins" if key in jq_builtins() else owners.get(key)
        if held is not None:
            raise JqLibraryError(f"jq library def {key} is defined twice: in {held} and in {owner}")
        owners[key] = owner


def _refuse_unequal_values(defs: Iterable[LibraryDef]) -> None:
    """Refuse a value name two of ``defs`` give with unequal content: a program that reaches both has one ``$name``."""
    given: dict[str, tuple[Any, str]] = {}
    for one in defs:
        for name, value in one.values.items():
            held, source = given.setdefault(name, (value, one.source))
            if held is not value and canonical_json(held) != canonical_json(value):
                raise JqLibraryError(
                    f"jq library value {name} is given twice with different content: in {source} and in {one.source}"
                )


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
