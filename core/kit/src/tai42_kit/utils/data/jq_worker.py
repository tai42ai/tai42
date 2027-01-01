"""The jq seam's program shape, its compile, and the jobs a compute worker runs.

Both sides of the seam use the program shape: the evaluation input every compiled program reads
(:func:`envelope`) and the source a program is built from (:class:`JqSource`). The rest runs inside
a worker process of
:func:`tai42_kit.compute.compute_pool`: a :class:`JqProgram` is composed with the jq library into a
:class:`JqSource`, compiled with the process environment sealed out (:func:`compile_jq`), and cached in
the worker under the digest the caller computed from the program and the library; the caller sends the
digest with every evaluation and the program only when the worker reports a miss, so a warm evaluation
ships the digest and the input text alone.
The values the library functions it reaches carry are bound at the compile, as jq binds a named argument: they are
constants of the compiled program, and no evaluation ships them.
The number of values an evaluation takes travels in the envelope and bounds the program itself, so a
worker runs every program to its end and keeps no evaluation's input past it; a program that ends
itself does so through the same end, ``halt`` ending its stream and ``halt_error`` raising.
A program emits each value as JSON text, which the worker parses (:func:`_parse_value`): a number the
program passes through keeps every digit it was written with, where the binding's own conversion makes
each number a double; a number the program computes is the double jq prints, to 17 digits.
A program that does not compile raises :class:`~tai42_kit.utils.data.jq_errors.JqCompileError`; one
that raises while it runs, :class:`~tai42_kit.utils.data.jq_errors.JqEvaluationError`.

A worker holds the last jq library it was handed, and a job that reads programs runs over it
(:func:`library_job`): the caller names the library by its digest and hands it over only to a worker that answers
:class:`~tai42_kit.utils.data.jq_errors.LibraryNeeded`.
"""

from __future__ import annotations

import json
import math
import re
import sys
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final

from cachetools import LRUCache
from tai42_contract.jq_library import FunctionText, canonical_json

from tai42_kit.settings import register_settings_reset
from tai42_kit.utils.data.jq_errors import JqCacheBoundError, JqCompileError, JqEvaluationError, LibraryNeeded
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.free_calls import free_calls, jq_builtins
from tai42_kit.utils.data.jq_reads.tokens import tokenize
from tai42_kit.utils.data.jq_settings import jq_settings

if TYPE_CHECKING:
    from tai42_kit.utils.data.jq_library import JqLibrary

# Two builtins the binding cannot observe, implemented in the generated line: libjq records
# ``halt`` and ``halt_error`` as a halted state and ends the stream with no value and no
# message, so the binding reads a halt as a plain end and keeps the halted state, input
# included, until the program's next run. ``halt`` is a break to a label around the whole
# program: the stream ends with no further value, as jq documents, and the state unwinds.
# ``halt_error`` is a jq error carrying its input as jq itself prints it (a string raw, any
# other value as compact JSON); its exit code is a process exit status an evaluation has no
# use for and is not carried. ``halt_error/0`` is redefined too, because jq binds its own
# ``def halt_error: halt_error(5);`` to the builtin before any program is read. Both are
# plain jq errors under the hood, so whatever catches a jq error catches them too (``try``,
# ``EXP?``, and ``?//``, which runs its body again with the next pattern), which a jq
# process would not allow.
_HALT_PREAMBLE = (
    "label $__halt | def halt: break $__halt; "
    'def halt_error($code): if ($code | type) != "number" then error("halt_error/1: number required") '
    'else error(if type == "string" then . else tojson end) end; '
    "def halt_error: halt_error(5); "
)

# Guard prefix that seals the process environment out of every compiled
# expression: ``env`` is shadowed by a builtin that raises when called (it cannot
# be substring-scanned — ``.env`` and ``{env: …}`` are legitimate), and ``$ENV``
# is bound to an empty object as the defense-in-depth floor. ``$ENV`` itself is a
# literal 4-char token with no splicing, so the compile rejects it up front with
# zero false negatives. The substring reject over-rejects (false positive) an
# expression that merely contains ``$ENV`` inside a string literal, key, or
# comment — a loud refusal, the correct bias for a security gate.
# The guard opens no paren: in jq's grammar ``label $x | Exp``, ``def …; Exp``
# and ``Term as $x | Exp`` take the whole remaining program, so the guarded program
# compiles exactly when the bare one does and an unbalanced ``)`` in the
# expression cannot close a scope the guard opened.
_GUARD_PREAMBLE = (
    'def env: error("jq: the env builtin is disabled '
    '(process environment is not readable from expressions)"); '
    "{} as $ENV | "
)

# The three envelope keys every compiled program reads its evaluation input from:
# ``d`` carries the data the expression is about (its ``.``), ``v`` the map of
# variable values, ``n`` the number of values the evaluation takes. The binding
# preamble unpacks ``d`` and ``v``; the bound around the author's text reads ``n``.
_ENVELOPE_DATA = "d"
_ENVELOPE_VARS = "v"
_ENVELOPE_COUNT = "n"

# The bound the executed program wraps the author's text in, the envelope's preamble
# between the opening and the text. jq's ``limit`` stops the text's stream after its
# ``n``-th value without resuming it, so every run reaches the end of its stream: the
# binding keeps a compiled program's state for its next run, and a state whose stream
# ended holds no input. The opening and the preamble stand on the generated line, so the
# author's text keeps its line numbers; the bound closes after two newlines, which end a
# trailing comment and a comment continued by a final backslash. Past the bound each
# value becomes its JSON text; the author's text ends inside the bound's parens, so a
# ``tojson`` it defines is not the one called.
# The closing opens with a last alternative that gives no value and names ``$__in``, which
# is bound inside the bound alone and which no author's text may name. Text that closes the
# bound's parens and opens others leaves that name undefined, and text that is no whole
# expression cannot stand before the comma: jq accepts the bounded text exactly when it
# accepts the author's text bare.
_BOUND_OPEN = f"limit(.{_ENVELOPE_COUNT}; ("
_BOUND_CLOSE = "\n\n, ($__in | [])[])) | tojson"

# Variable names an author may not bind, because the binding mechanism and jq
# reserve them: ``__in`` is the envelope binding, ``ENV`` the sealed environment
# object, ``__loc__`` a jq built-in location variable. ``__in`` is not readable
# either: an expression or a prelude that names ``$__in`` is refused before the
# compile (``_ENVELOPE_VARIABLE_RE``), so the data reaches a program only as ``.``
# and each variable only as its own ``$name``.
_RESERVED_VARIABLE_NAMES = frozenset({"__in", "ENV", "__loc__"})

# ``$__in`` as a whole token (``$__inbox`` is another name). Like the ``$ENV``
# check, a match inside a string literal or a comment is refused too.
_ENVELOPE_VARIABLE_RE = re.compile(r"\$__in\b")

# A name jq can both read as a field (``$__in.v.<name>``) and bind as ``$<name>``.
_VARIABLE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# The layout of jq's compile-error text. An error jq locates is its cause, `` at <top-level>, line N, column C:``,
# the compiled text's line N indented by four spaces and a line of carets under the column; one it does not locate is
# the cause alone; the count of the errors comes last. Only the layout is read, never a cause: a cause may hold a line
# break, may lack the ``jq: error: `` prefix, and may be worded in any way.
_LOCATED_ERROR_RE = re.compile(
    r"(?P<cause>.*?) at <top-level>, line (?P<line>\d+), column (?P<column>\d+):\n {4}[^\n]*\n {4} *\^*\n", re.DOTALL
)
_UNLOCATED_ERROR_RE = re.compile(r"(?P<cause>jq: error: [^\n]*)\n")
_ERROR_COUNT_RE = re.compile(r"jq: \d+ compile errors?\Z")


def envelope(payload: Any, variables: dict[str, Any] | None, count: int) -> dict[str, Any]:
    """The evaluation input every compiled program takes.

    The data lands under ``d`` (the expression's ``.``), the variable values under ``v``
    and ``count``, the number of values the run takes, under ``n``; the program the
    compile builds unpacks ``d`` and ``v`` back into ``.`` and the named ``$name``
    bindings and emits at most ``n`` values.
    """
    return {_ENVELOPE_VARS: dict(variables or {}), _ENVELOPE_DATA: payload, _ENVELOPE_COUNT: count}


@dataclass(frozen=True, slots=True)
class JqProgram:
    """A program as its caller names it: the author's expression, its prelude and the variable names it may read.

    ``functions`` count as functions of the jq library for this program alone.
    """

    expression: str
    prelude: str
    variables: tuple[str, ...]
    functions: tuple[FunctionText, ...] = ()


@dataclass(frozen=True, slots=True)
class ComposedDef:
    """A jq library def composed into a prelude: where its text sits there, and which def it is."""

    first_line: int
    """The prelude line its text starts on, ``1`` for the prelude's first."""
    lines: int
    """How many lines its text spans."""
    source: str
    """Where it comes from, as a message names it: ``jq library file 'lib/a.jq'``."""
    key: str
    """Its ``name/arity``."""


@dataclass(frozen=True, slots=True)
class PlacedDef:
    """A def of the caller's own prelude composed into a prelude: where its text sits there, and which def it is."""

    first_line: int
    """The prelude line its text starts on, ``1`` for the prelude's first."""
    lines: int
    """How many lines its text spans."""
    key: str
    """Its ``name/arity``."""


@dataclass(frozen=True, slots=True)
class JqSource:
    """What a program is built from.

    ``prelude`` is a run of ``def`` declarations the expression may call; ``variables`` the
    tuple of variable NAMES the expression may read as ``$name`` (their values arrive per
    evaluation through the envelope). ``library`` holds the jq library defs the prelude opens
    with, in prelude order, each line after the last of the one before; a compile error on one of
    their lines names that def's source and the def. ``own`` holds the caller's defs the prelude
    goes on with, in the same order, where the caller's prelude was split into its defs; a compile
    error on one of their lines names the def. ``values`` holds the JSON values the library defs
    read as ``$name``, by name, which the compile binds.
    """

    expression: str
    prelude: str
    variables: tuple[str, ...]
    library: tuple[ComposedDef, ...] = ()
    own: tuple[PlacedDef, ...] = ()
    values: Mapping[str, Any] = field(default_factory=dict)

    @property
    def library_lines(self) -> int:
        """How many of the prelude's first lines are library defs."""
        return library_lines(self.library)


def library_lines(library: Sequence[ComposedDef]) -> int:
    """How many lines the composed defs ``library`` span from the prelude's first."""
    return library[-1].first_line + library[-1].lines - 1 if library else 0


def _binding_preamble(variable_names: tuple[str, ...]) -> str:
    """The generated jq that unpacks the ``{"v": {…}, "d": data, "n": count}`` envelope.

    ``.`` starts as the envelope: it is captured as ``$__in``, each name is bound from
    ``$__in.v.<name>`` to ``$<name>`` (readable anywhere, inside ``map(...)`` too), and
    ``$__in.d`` restores the data as ``.``. What follows the closing pipe takes the whole
    remaining program, so the author's text placed there bare compiles exactly when it does
    alone with the variable names defined. The preamble holds no newline.
    """
    bindings = "".join(f"$__in.{_ENVELOPE_VARS}.{name} as ${name} | " for name in variable_names)
    return f". as $__in | {bindings}$__in.{_ENVELOPE_DATA} | "


def _def_at[D: (ComposedDef, PlacedDef)](defs: Sequence[D], line: int) -> tuple[D, int]:
    """The def of ``defs`` whose text holds the prelude line ``line``, and the line within that text."""
    definition = next(definition for definition in reversed(defs) if definition.first_line <= line)
    return definition, line - definition.first_line + 1


@dataclass(frozen=True, slots=True)
class _CompileError:
    """One error of a jq compile."""

    cause: str
    """What failed, as jq words it."""
    place: tuple[int, int] | None
    """The compiled text's line and column, where jq located it."""


def _read_compile_errors(text: str) -> tuple[list[_CompileError], str]:
    """The errors jq's compile-error ``text`` tells, in order, and its closing count line.

    Raises ``RuntimeError``, which holds nothing of ``text``, where a part of it is not of jq's layout.
    """
    errors: list[_CompileError] = []
    position = 0
    while True:
        if located := _LOCATED_ERROR_RE.match(text, position):
            errors.append(_CompileError(located["cause"], (int(located["line"]), int(located["column"]))))
            position = located.end()
        elif unlocated := _UNLOCATED_ERROR_RE.match(text, position):
            errors.append(_CompileError(unlocated["cause"], None))
            position = unlocated.end()
        elif count := _ERROR_COUNT_RE.match(text, position):
            return errors, count.group()
        else:
            raise RuntimeError("jq: the compile error's text is not of the shape the kit reads")


def _author_message(text: str, prelude_lines: int, source: JqSource) -> str:
    """Jq's compile-error ``text`` for the compiled text, located in the author's own lines, no source line quoted.

    Who is told of a failure may not be who may read the text that failed, so each error is its
    cause and its place alone. The compiled text is one generated line followed by the author's text: line
    ``L`` of the compiled text is the author's line ``L - 1``. On a line of a library def the
    message names its source and def and the line within the def's text (``at jq library file
    'lib/a.jq', def name/0, line 1``), whose first line starts at its ``def``; on one of the
    caller's own prelude lines after the library it is ``at <prelude>`` (numbered from the caller's
    first, or within the def where ``source.own`` names it: ``at <prelude>, def name/0, line 1``),
    else ``at <top-level>`` on the expression's own line. An error on the generated line, or one jq
    gives no place, is about the program as a whole and is its cause alone. Raises ``RuntimeError``
    where ``text`` is not of jq's layout.
    """
    library, library_lines = source.library, source.library_lines

    def _located(error: _CompileError) -> str:
        if error.place is None or error.place[0] == 1:
            return error.cause
        line, column = error.place[0] - 1, error.place[1]
        if line <= library_lines:
            definition, within = _def_at(library, line)
            return f"{error.cause} at {definition.source}, def {definition.key}, line {within}, column {column}"
        if line <= prelude_lines and source.own:
            own, within = _def_at(source.own, line)
            return f"{error.cause} at <prelude>, def {own.key}, line {within}, column {column}"
        if line <= prelude_lines:
            return f"{error.cause} at <prelude>, line {line - library_lines}, column {column}"
        return f"{error.cause} at <top-level>, line {line - prelude_lines}, column {column}"

    errors, count = _read_compile_errors(text)
    return "\n".join([*map(_located, errors), count])


def is_empty_expression(expression: str) -> bool:
    """Whether ``expression`` is the empty jq program, which :func:`compile_jq` refuses: blank text only."""
    return not expression.strip()


def _refuse_variable_names(source: JqSource) -> None:
    """Raise :class:`JqCompileError` for a variable name of ``source`` no program may bind."""
    variable_names = source.variables
    reserved = sorted(_RESERVED_VARIABLE_NAMES.intersection(variable_names))
    if reserved:
        raise JqCompileError(f"jq: the variable name(s) {reserved} are reserved and cannot be bound as jq variables")
    invalid = sorted(name for name in variable_names if not _VARIABLE_NAME_RE.fullmatch(name))
    if invalid:
        raise JqCompileError(f"jq: the variable name(s) {invalid} are not jq identifiers and cannot be bound")
    # The envelope's variables are bound in front of the library defs, so one of a value's name would hide the value
    # from the def that reads it.
    given = sorted(source.values.keys() & variable_names)
    if given:
        raise JqCompileError(f"jq: ${given[0]} is bound by a library function; a program cannot bind it")


def _author_text(source: JqSource) -> tuple[str, int]:
    """The author's text of ``source`` (prelude, then expression on its own line) and the prelude's line count.

    Raises :class:`JqCompileError` for every refusal :func:`compile_jq` makes before jq sees the text.
    """
    expression, prelude = source.expression, source.prelude
    if "$ENV" in expression or "$ENV" in prelude:
        raise JqCompileError("jq: $ENV is disabled (process environment is not readable from expressions)")
    if _ENVELOPE_VARIABLE_RE.search(expression) or _ENVELOPE_VARIABLE_RE.search(prelude):
        raise JqCompileError("jq: $__in is reserved (the binding envelope is not readable from expressions)")
    _refuse_variable_names(source)
    # jq takes the program as a NUL-terminated C string, so it would compile the text before a NUL.
    if "\x00" in expression or "\x00" in prelude:
        raise JqCompileError("jq: the program contains a NUL character (U+0000), which jq cannot compile")
    # The prelude ends with a newline so the expression starts its own line, the one
    # after the prelude's last.
    if prelude and not prelude.endswith("\n"):
        prelude += "\n"
    author_text = prelude + expression
    refusal: str | None = None
    try:
        author_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        refusal = f"jq: the program is not valid Unicode text at offset {exc.start}: {exc.reason}"
    # Raised outside the ``except`` block, which would leave the encoder's error, the program whole in it, on
    # ``__context__``.
    if refusal is not None:
        raise JqCompileError(refusal)
    if is_empty_expression(expression):
        raise JqCompileError('jq: the expression is empty (try ".")')
    return author_text, prelude.count("\n")


def compile_jq(source: JqSource):
    """Compile ``source`` over the envelope with the process environment sealed out.

    Raises :class:`JqCompileError` on a syntax error (a ``module``, ``include`` or ``import``
    directive among them), a reference to an undeclared ``$name``, a reserved variable name, a
    variable name that is not a jq identifier or is that of a value of ``source.values``, a
    reference to ``$ENV`` / ``$__in``, a NUL character, text that is not valid Unicode, or an
    empty expression; jq's message names the author's own line and column, ``at <prelude>`` for an
    error inside the caller's prelude (with the def, and counted from it, where ``source.own``
    names it) and the source and def, counted from the def, for an error inside a library def of
    ``source.library``. Inside the program ``$__loc__`` reports the compiled text's line: one
    generated line, then the prelude (its library defs first), then the expression, so an author's
    line reports itself plus one plus ``source.library_lines``.

    The program returned wraps the author's text in the bound (``limit`` over the envelope's ``n``),
    which emits the text's first ``n`` values over the same ``.``, each as JSON text. That wrapped text
    is compiled first; only where jq refuses it is the author's text compiled bare, whose refusal is the
    one raised. Wrapping cannot change what compiles, so a wrapped text refused whose bare text compiles
    raises ``RuntimeError``.

    The compiled program implements ``halt`` as the end of its stream and ``halt_error`` as a
    runtime error carrying its input, so a halt is never read as an empty result.
    """
    return _compile_bounded(source, _bounded_text(source))


# The generated line every compiled text opens with, in front of the envelope's preamble. It holds no newline.
_GENERATED: Final = _HALT_PREAMBLE + _GUARD_PREAMBLE


def _bounded_text(source: JqSource) -> str:
    """The text :func:`compile_jq` runs for ``source``, with every refusal it makes before jq sees a text."""
    author_text, _prelude_lines = _author_text(source)
    return f"{_GENERATED}{_BOUND_OPEN}{_binding_preamble(source.variables)}\n{author_text}{_BOUND_CLOSE}"


def _compile_text(text: str, values: Mapping[str, Any]):
    """Jq's compile of ``text`` with ``values`` bound as its named arguments."""
    # Opt-in dependency (the "jq" extra) — imported at call time so the module
    # (and the utils.data namespace) stays importable without it.
    import jq

    return jq.compile(text, args=dict(values) if values else None)


def _compile_bounded(source: JqSource, bounded: str):
    """Compile ``bounded``, the text :func:`_bounded_text` gives for ``source``.

    Raises what :func:`_compile_bare` raises for a ``source`` jq refuses, and ``RuntimeError`` with jq's error where
    the bounded text alone is refused.
    """
    try:
        return _compile_text(bounded, source.values)
    except ValueError as exc:
        refusal = str(exc)
    # Outside the ``except`` block, which would leave jq's error on the refusal's ``__context__``.
    _compile_bare(source)
    raise RuntimeError(f"jq: the bounded form of a program that compiles bare does not compile: {refusal}")


def _compile_bare(source: JqSource) -> None:
    """Compile the author's text of ``source`` bare, which tells why and where jq refuses it.

    Raises the :class:`JqCompileError` :func:`compile_jq` documents, or ``RuntimeError`` where jq's error is not of the
    layout the kit reads. Neither holds jq's own error, as ``__cause__`` or as ``__context__``, nor the line of the
    program it quotes.
    """
    author_text, prelude_lines = _author_text(source)
    error_text: str | None = None
    try:
        # The generated text is exactly one line, so the author's text starts on line 2 whole.
        _compile_text(f"{_GENERATED}{_binding_preamble(source.variables)}\n{author_text}", source.values)
    except ValueError as exc:
        error_text = str(exc)
    # Read and raised outside the ``except`` block, which would leave jq's error on ``__context__``.
    if error_text is not None:
        raise JqCompileError(_author_message(error_text, prelude_lines, source))


@dataclass(frozen=True, slots=True)
class _CompiledProgram:
    program: Any
    weight: int
    """Its memory in bytes, as :func:`_weight` puts it."""
    files: frozenset[str]
    """The ids of the library files whose defs the program carries."""


# Measured with jq 1.13.0: a program of one short expression takes about 14 KB; the others take about 15 to 35 bytes for
# each byte of their text, and those whose defs come from a library about 22. A call of a builtin adds up to about
# 45 KB whatever the text's length, the regex ones the most. A value bound to a program takes about 12 bytes for each
# byte of its JSON, however many of the program's defs read it.
_PROGRAM_BYTES: Final = 4096
_BYTES_PER_TEXT_BYTE: Final = 28
_BYTES_PER_VALUE_BYTE: Final = 12


def _weight(bounded: str, values: Mapping[str, Any]) -> int:
    """The memory in bytes the compiled ``bounded`` text is taken to hold with ``values`` bound to it."""
    text_bytes = len(bounded.encode("utf-8"))
    value_bytes = sum(len(canonical_json(value)) for value in values.values())
    return _PROGRAM_BYTES + _BYTES_PER_TEXT_BYTE * text_bytes + _BYTES_PER_VALUE_BYTE * value_bytes


# This worker's compiled programs, keyed by the caller's digest of their source; their weights come to at most
# ``JQ_COMPILED_CACHE_BYTES``, the least recently used program dropped first.
# Made on first use and dropped on a settings reset.
_compiled: LRUCache[str, _CompiledProgram] | None = None


@register_settings_reset
def _drop_compiled_cache() -> None:
    global _compiled
    _compiled = None


def _compiled_cache() -> LRUCache[str, _CompiledProgram]:
    global _compiled
    cache = _compiled
    if cache is None:
        bound = jq_settings().compiled_cache_bytes
        cache = _compiled = LRUCache(maxsize=bound, getsizeof=lambda entry: entry.weight)
    return cache


# The jq library this worker composes with: the last one it was handed.
_library: JqLibrary | None = None


def library_job[T](library: str | JqLibrary, job: Callable[..., T], *args: Any) -> T:
    """What ``job`` gives for the jq library and ``args``.

    ``library`` is the library itself, held by this worker from then on, or the digest of the one to use: a worker
    that holds another raises :class:`~tai42_kit.utils.data.jq_errors.LibraryNeeded`.
    """
    global _library
    if not isinstance(library, str):
        _library = library
        _view.cache_clear()
        _with_functions.cache_clear()
    elif _library is None or _library.digest != library:
        raise LibraryNeeded(library)
    return job(_library, *args)


def view_job[T](library: JqLibrary, principal: str, job: Callable[..., T], *args: Any) -> T:
    """What ``job`` gives for ``principal``'s view of ``library`` and ``args``."""
    return job(_view(library, principal), *args)


@lru_cache(maxsize=1)
def _view(library: JqLibrary, principal: str) -> JqLibrary:
    """``principal``'s view of ``library``, held for the next programs composed in it."""
    return library.view_of(principal)


@lru_cache(maxsize=1)
def _with_functions(library: JqLibrary, functions: tuple[FunctionText, ...]) -> JqLibrary:
    """``library`` with the ``functions`` a program carries, held for the next programs that carry the same."""
    return library.with_functions(functions)


def _compile_into_cache(library: JqLibrary, key: str, program: JqProgram) -> _CompiledProgram:
    """Compose ``program`` with ``library``, compile it and cache it under ``key``.

    Raises :class:`JqCacheBoundError`, before any compile and with the cache unchanged, when the program is
    heavier than the cache's bound.
    """
    cache = _compiled_cache()
    bound = int(cache.maxsize)
    source, files = composed_source(library, program)
    bounded = _bounded_text(source)
    weight = _weight(bounded, source.values)
    if weight > bound:
        raise JqCacheBoundError.over_bound(weight, bound)
    compiled = _CompiledProgram(_compile_bounded(source, bounded), weight, files)
    cache[key] = compiled
    return compiled


def _run(program: Any, input_text: str) -> list[Any]:
    # Nothing but the program runs inside the iteration, so jq's ``ValueError`` here is the program's.
    try:
        texts = list(program.input_text(input_text))
    except ValueError as exc:
        raise JqEvaluationError(str(exc)) from exc
    return [_parse_value(text) for text in texts]


def _parse_value(text: str) -> Any:
    """The value of one emitted JSON text, an integer with every digit jq wrote.

    Raises :class:`JqEvaluationError` for a text Python cannot hold as a value: an integer past the
    interpreter's digit limit, or nesting past its recursion limit or past the depth jq writes out
    (jq puts a bare ``<skipped: too deep>`` there, which is not JSON).
    """
    try:
        return json.loads(text, parse_float=_parse_fraction)
    except (ValueError, RecursionError) as exc:
        raise JqEvaluationError(f"jq: a result value cannot be read: {exc}") from exc


def _parse_fraction(text: str) -> int | float:
    """A number jq wrote with a fraction or an exponent: an integral one as an ``int``, else a ``float``.

    jq has no infinity: a number at or past the double's range is the largest double, a ``float``.
    """
    number = float(text)
    if abs(number) >= sys.float_info.max:
        return math.copysign(sys.float_info.max, number)
    return int(number) if number.is_integer() else number


def composed_source(library: JqLibrary, program: JqProgram) -> tuple[JqSource, frozenset[str]]:
    """What ``program`` compiles from with the ``library`` defs it calls, and the ids of the files those come from."""
    if program.functions:
        library = _with_functions(library, program.functions)
    composition = library.compose(program.expression, program.prelude)
    source = JqSource(
        program.expression,
        composition.prelude,
        program.variables,
        composition.library,
        composition.own,
        composition.values,
    )
    return source, composition.files


def compile_job(library: JqLibrary, key: str, program: JqProgram) -> frozenset[str]:
    """Compose and compile ``program`` into this worker's cache under ``key``; the library files it carries defs of.

    Raises the compile's :class:`JqCompileError`, or :class:`JqCacheBoundError` for a program heavier than
    ``JQ_COMPILED_CACHE_BYTES``.
    """
    compiled = _compiled_cache().get(key) or _compile_into_cache(library, key, program)
    return compiled.files


def evaluate_cached_job(key: str, input_text: str) -> tuple[list[Any], frozenset[str]] | None:
    """Every value the program cached under ``key`` emits over the envelope ``input_text``, and its library files.

    The program emits at most the envelope's count of values (:func:`envelope`). ``None`` when
    this worker holds no program under ``key``: the caller then sends the program through
    :func:`compile_and_evaluate_job`. A program that raises while it runs raises
    :class:`JqEvaluationError` with jq's message, and so does a value that cannot be read
    (:func:`_parse_value`), with Python's.
    """
    compiled = _compiled_cache().get(key)
    if compiled is None:
        return None
    return _run(compiled.program, input_text), compiled.files


def compile_and_evaluate_job(
    library: JqLibrary, key: str, program: JqProgram, input_text: str
) -> tuple[list[Any], frozenset[str]]:
    """Compile as :func:`compile_job` does, then evaluate as :func:`evaluate_cached_job` does.

    What the compile raises, it raises before anything is evaluated.
    """
    compiled = _compiled_cache().get(key) or _compile_into_cache(library, key, program)
    return _run(compiled.program, input_text), compiled.files


def def_groups_job(library: JqLibrary, files: Set[str], most: int) -> list[list[tuple[str, str, int]]]:
    """:meth:`~tai42_kit.utils.data.jq_library.JqLibrary.groups`, each def as its file, name and arity."""
    return [[(one.source, one.name, one.arity) for one in group] for group in library.groups(files, most)]


def callers_job(library: JqLibrary, files: Set[str]) -> dict[str, list[tuple[str, str]]]:
    """:meth:`~tai42_kit.utils.data.jq_library.JqLibrary.callers`."""
    return library.callers(files)


def refused_defs_job(
    library: JqLibrary, defs: Sequence[tuple[str, str, int]]
) -> list[tuple[tuple[str, str, int], str]]:
    """The first def of each file a call of which does not compile, with the refusal, as it follows the file's name.

    ``defs`` are defs of ``library``, each its file, name and arity; the answer keeps their order. A call hands a def
    its arguments alone, with no variable bound but the values of the library functions it reaches. The calls are
    compiled as one program, in halves where that is refused, and the worker's cache is left as it is.
    """
    if not defs:
        return []
    calls = ", ".join(name if arity == 0 else f"{name}({'; '.join('.' * arity)})" for _file, name, arity in defs)
    try:
        _compile_bare(composed_source(library, JqProgram(calls, "", ()))[0])
    except JqCompileError as exc:
        if len(defs) == 1:
            return [(defs[0], _def_refusal(library, *defs[0][1:], exc))]
        half = len(defs) // 2
        first = refused_defs_job(library, defs[:half])
        refused = {one[0] for one, _message in first}
        return first + refused_defs_job(library, [one for one in defs[half:] if one[0] not in refused])
    return []


def _def_refusal(library: JqLibrary, name: str, arity: int, exc: JqCompileError) -> str:
    """Why the def ``name`` of ``arity``, refused with ``exc``, does not compile.

    A call it writes that is not defined for it is given by jq's own text, any other cause with the def's name.
    """
    unread = library.unread_def(name, arity)
    if unread is not None:
        return f", def {name}/{arity} cannot be read: {unread}"
    undefined = library.undefined_call(name, arity)
    if undefined is not None:
        return f": {undefined} is not defined"
    return f", def {name}/{arity} does not compile: {exc}"


def undefined_calls_job(
    library: JqLibrary, texts: Sequence[str], functions: Sequence[FunctionText] = ()
) -> list[frozenset[str] | None]:
    """:func:`calls_nothing_defines` of each of ``texts``, over ``library`` with ``functions``."""
    library = library.with_functions(functions)
    return [calls_nothing_defines(library, text) for text in texts]


def calls_nothing_defines(library: JqLibrary, text: str) -> frozenset[str] | None:
    """The ``name/arity`` the program ``text`` calls that neither ``library`` nor jq defines.

    ``None`` for a text that cannot be read for its calls.
    """
    try:
        calls = free_calls(tokenize(text))
    except (UnboundedProgramError, RecursionError):
        return None
    return frozenset(call for call in calls - jq_builtins() if not library.defines(*_name_and_arity(call)))


def _name_and_arity(call: str) -> tuple[str, int]:
    name, _, arity = call.rpartition("/")
    return name, int(arity)
