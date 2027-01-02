"""jq compilation and bounded evaluation in a compute worker, with the process environment sealed out.

The compile and the evaluation of a jq program run in a worker process of
:func:`tai42_kit.compute.compute_pool` (the jq binding holds the GIL for both), under the
``JQ_TIMEOUT_SECONDS`` budget: a job past it has its worker killed, so the caller's event loop
keeps serving while a program runs and a runaway program is stopped. The program shape and the
per-worker compiled cache live in :mod:`~tai42_kit.utils.data.jq_worker`.

The author's program's failure — it does not compile, it raised while it ran, it ran past
``JQ_TIMEOUT_SECONDS``, it is heavier than ``JQ_COMPILED_CACHE_BYTES``, or it emitted nothing where a value is
required — raises a :class:`~tai42_kit.utils.data.jq_errors.JqProgramError` (``JqCompileError``,
``JqEvaluationError``, ``JqBudgetExceededError``, ``JqCacheBoundError``, ``JqNoOutputError``): bad input, never a
transport failure. A failure of the pool to run it raises the pool's own error and is never reworded here. A caller
catches ``JqProgramError``, never ``ValueError`` or ``TimeoutError``.

Every program reads ``$current_user`` (:data:`CURRENT_USER_VARIABLE`), the id of the account the run acts as, or null
where none is bound: bound here alone (:func:`_current_user`), never handed over by a caller. Within
:func:`current_user_of_record` it is the account a record stored of the run it belongs to.
"""

import asyncio
import enum
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence, Set
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

from tai42_contract.access_control import acting_principal
from tai42_contract.jq_library import FunctionText

from tai42_kit.compute import compute_pool
from tai42_kit.compute.settings import compute_settings
from tai42_kit.utils.data.jq_errors import JqBudgetExceededError, JqLibraryFileError, JqNoOutputError, LibraryNeeded
from tai42_kit.utils.data.jq_library import JqLibrary, joined_digest, sources_digest
from tai42_kit.utils.data.jq_library_provider import current_library, note_library_reads, pinned
from tai42_kit.utils.data.jq_settings import JqSettings, jq_settings
from tai42_kit.utils.data.jq_worker import (
    JqProgram,
    callers_job,
    compile_and_evaluate_job,
    compile_job,
    def_groups_job,
    envelope,
    evaluate_cached_job,
    library_job,
    refused_defs_job,
    undefined_calls_job,
    view_job,
)
from tai42_kit.utils.json_bytes import json_bytes

__all__ = [
    "CURRENT_USER_VARIABLE",
    "JqSettings",
    "compile_check",
    "current_user",
    "current_user_of_record",
    "jq_settings",
    "library_callers",
    "library_refusals",
    "run_jq_bounded",
    "run_jq_first",
    "run_with_library",
    "undefined_calls",
]


# The variable every program reads the account the run acts as from.
CURRENT_USER_VARIABLE: Final = "current_user"


class _NoRecord(enum.Enum):
    """No record's scope is open: another state than an open record that stored no account."""

    NO_RECORD = enum.auto()


_record_member: ContextVar[str | _NoRecord | None] = ContextVar("tai42_jq_record_member", default=_NoRecord.NO_RECORD)


@contextmanager
def current_user_of_record(member: str | None) -> Iterator[None]:
    """Within the block every jq reads ``$current_user`` as ``member``, in place of the acting principal.

    ``member`` is the id a record stored of the account its run acted as, ``None`` read as null. For a consumer that
    runs a run's programs from its record, later or again, so they read what the run read. Binds nothing else: who
    acts stays as bound.
    """
    token = _record_member.set(member)
    try:
        yield
    finally:
        _record_member.reset(token)


def current_user() -> str | None:
    """What ``$current_user`` reads here: the open record's member, else the acting principal.

    For a consumer whose record keeps a program to run later: what it stores is what :func:`current_user_of_record`
    is given then.
    """
    member = _record_member.get()
    return acting_principal() if isinstance(member, _NoRecord) else member


def _to_json_base(o: Any) -> Any:
    """The JSON value of a plain ``Enum`` member or a ``UUID``; any other type has none."""
    if isinstance(o, enum.Enum):
        return o.value
    if isinstance(o, uuid.UUID):
        return str(o)
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def _envelope_text(document: Any) -> str:
    """The envelope as JSON text for jq's ``input_text``.

    Every value and key gives the jq result ``json.dumps`` text gives, or the same ``TypeError`` text, except
    that a non-finite float reaches jq as ``null``, a plain ``Enum`` member or a ``UUID`` as its value or string,
    and a lone surrogate is refused with a ``TypeError``.
    """
    return json_bytes(document, default=_to_json_base, any_int=True).decode()


def _digest(library_digest: str, program: JqProgram) -> str:
    """The digest a worker caches ``program`` under, with its functions and the library ``library_digest`` names."""
    library = joined_digest(library_digest, program.functions)
    return sources_digest([(library, program.expression, program.prelude, *program.variables)])


def _bound_names(variables: Iterable[str]) -> tuple[str, ...]:
    """The names a program is compiled with: a caller's ``variables`` and ``$current_user``, refused among them."""
    names = set(variables)
    if CURRENT_USER_VARIABLE in names:
        raise ValueError(f"jq: ${CURRENT_USER_VARIABLE} is bound by the platform and cannot be passed as a variable")
    return tuple(sorted({*names, CURRENT_USER_VARIABLE}))


def _keyed_program(
    library: JqLibrary, expression: str, prelude: str, variables: Iterable[str], functions: Iterable[FunctionText]
) -> tuple[JqProgram, str]:
    """The program a worker is sent, and the digest it caches it under over ``library``."""
    program = JqProgram(expression, prelude, _bound_names(variables), tuple(functions))
    return program, _digest(library.digest, program)


def _budget_exceeded(stage: str, timeout: float) -> JqBudgetExceededError:
    """The error of a jq ``stage`` killed past its ``timeout``, naming the budget."""
    return JqBudgetExceededError(f"jq {stage} exceeded {timeout}s (JQ_TIMEOUT_SECONDS); its worker was killed")


async def _run_over[T](library: JqLibrary, job: Callable[..., T], *args: Any, timeout: float) -> T:
    """What ``job(library, *args)`` gives in a compute worker; one that holds another library is handed it.

    A view is made in the worker of the library it is a view of, so the views of one library are handed over once.
    """
    if library.whole is not None:
        return await _run_over(library.whole, view_job, library.principal, job, *args, timeout=timeout)
    pool = compute_pool()
    try:
        return await pool.run(library_job, library.digest, job, *args, timeout=timeout)
    except LibraryNeeded:
        return await pool.run(library_job, library, job, *args, timeout=timeout)


async def run_with_library[T](job: Callable[..., T], *args: Any, timeout: float | None = None) -> T:
    """What ``job(library, *args)`` gives in a compute worker, ``library`` the current jq library.

    ``job`` is a module's function and ``args`` are values a worker process can be sent. The library is named by its
    digest and handed over only to a worker that holds another. The job is killed with its worker past ``timeout``
    seconds, ``JQ_TIMEOUT_SECONDS`` where none is given, and raises
    :class:`~tai42_kit.utils.data.jq_errors.JqBudgetExceededError`; what the job raises, and a failure of the pool,
    propagate as they are.
    """
    budget = jq_settings().timeout_seconds if timeout is None else timeout
    try:
        return await _run_over(await current_library(), job, *args, timeout=budget)
    except TimeoutError as exc:
        raise JqBudgetExceededError(f"jq {job.__name__} exceeded {budget}s; its worker was killed") from exc


async def undefined_calls(texts: Sequence[str], functions: Iterable[FunctionText] = ()) -> list[frozenset[str] | None]:
    """Per jq program of ``texts``, every ``name/arity`` it calls that neither the jq library nor jq defines.

    ``functions`` count as functions of the library for this call alone, refused as :func:`compile_check` refuses them.
    ``None`` for a text that cannot be read for its calls. The texts are read in one job, through
    :func:`run_with_library`; nothing is compiled.
    """
    if not texts:
        return []
    return await run_with_library(undefined_calls_job, texts, tuple(functions))


# The most defs the calls of one compile job reach. jq's compile time grows faster than a program's count of defs, so a
# job of this many ends well inside ``JQ_TIMEOUT_SECONDS`` on a loaded host.
_JOB_DEFS: Final = 1000


async def library_refusals(library: JqLibrary, files: Set[str]) -> list[JqLibraryFileError]:
    """Why each of the ``files`` of ``library`` that does not compile is refused, one error a file.

    A file that is not a run of top-level defs comes first, then each other in library order of its first def that does
    not compile, which the error names; a call that def writes to one not defined for it is named alone, with jq's
    text. A def compiles with every def it calls and reads only its arguments. The defs are compiled many in one job,
    whatever their files; a job past ``JQ_TIMEOUT_SECONDS`` refuses the file of its first.
    """
    # As many jobs at once as there are workers: a worker asks for the library with its first job alone.
    places = asyncio.Semaphore(compute_settings().workers)

    async def refused(group: Sequence[tuple[str, str, int]]) -> list[tuple[str, str]]:
        """Each file refused for a def of ``group``, with the reason."""
        try:
            async with places:
                found = await run_with_library(refused_defs_job, group)
        except JqBudgetExceededError as exc:
            return [(group[0][0], f" does not compile: {exc}")]
        return [(file, message) for (file, _name, _arity), message in found]

    with pinned(library):
        groups = await run_with_library(def_groups_job, files, _JOB_DEFS)
        outcomes = await asyncio.gather(*map(refused, groups), return_exceptions=True)
    reasons = {file: library.unread[file] for file in sorted(files & library.unread.keys())}
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
        for file, reason in outcome:
            reasons.setdefault(file, reason)
    return [JqLibraryFileError(file, reason) for file, reason in reasons.items()]


async def library_callers(library: JqLibrary, files: Set[str]) -> dict[str, list[tuple[str, str]]]:
    """Who calls the defs of each of the ``files`` of ``library``, as its ``callers`` gives them, read in a worker."""
    with pinned(library):
        return await run_with_library(callers_job, files)


async def compile_check(
    expression: str, *, prelude: str = "", variables: Iterable[str] = (), functions: Iterable[FunctionText] = ()
) -> None:
    """Prove ``expression`` is a valid jq program, with ``variables`` predeclared as named ``$name`` bindings.

    jq resolves variable references at compile time, so an expression that will read a
    ``$name`` bound only at evaluation must have that name declared here or it fails to
    compile; the bound VALUES are irrelevant to a compile check. ``prelude`` is the run of
    ``def`` declarations the expression may call, as in :func:`run_jq_first`; the jq library defs
    the expression calls are composed in front of the defs of it the expression reaches. Where either
    cannot be read for its calls, the whole ``prelude`` is compiled, with every library def their names
    reach. ``functions`` count as functions of the jq library for this call alone: its defs may call them, and they each
    other; one the library or ``functions`` has already raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming both owners. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqCompileError` on a syntax error, a reference to a
    variable outside ``variables`` and ``$current_user``, or a reserved name. ``$current_user``, the id of the account
    the run acts as or null, is declared for every program; ``variables`` naming it raises a plain ``ValueError``.
    The compile runs in a compute worker under
    ``JQ_TIMEOUT_SECONDS`` (:class:`~tai42_kit.utils.data.jq_errors.JqBudgetExceededError` past it)
    and leaves the program in that worker's cache. A program heavier than ``JQ_COMPILED_CACHE_BYTES``
    raises :class:`~tai42_kit.utils.data.jq_errors.JqCacheBoundError`.
    """
    library = await current_library()
    program, key = _keyed_program(library, expression, prelude, variables, functions)
    timeout = jq_settings().timeout_seconds
    try:
        files = await _run_over(library, compile_job, key, program, timeout=timeout)
    except TimeoutError as exc:
        # The pool's timeout of a jq job is the author's program running past its budget.
        raise _budget_exceeded("compile", timeout) from exc
    note_library_reads(files)


async def _evaluate(
    expression: str,
    payload: Any,
    prelude: str,
    variables: dict[str, Any],
    count: int,
    functions: Iterable[FunctionText] = (),
) -> list[Any]:
    """The first ``count`` values ``expression`` emits over ``payload``, evaluated in a compute worker.

    The worker is sent the program's digest and the envelope text; only when it holds no program under that
    digest is the program sent, composed there as :func:`compile_check` says, compiled and cached. Past
    ``JQ_TIMEOUT_SECONDS`` raises :class:`~tai42_kit.utils.data.jq_errors.JqBudgetExceededError`; a program heavier
    than ``JQ_COMPILED_CACHE_BYTES`` raises :class:`~tai42_kit.utils.data.jq_errors.JqCacheBoundError`.
    """
    library = await current_library()
    program, key = _keyed_program(library, expression, prelude, variables, functions)
    input_text = _envelope_text(envelope(payload, {**variables, CURRENT_USER_VARIABLE: current_user()}, count))
    timeout = jq_settings().timeout_seconds
    try:
        outcome = await compute_pool().run(evaluate_cached_job, key, input_text, timeout=timeout)
        if outcome is None:
            outcome = await _run_over(library, compile_and_evaluate_job, key, program, input_text, timeout=timeout)
    except TimeoutError as exc:
        raise _budget_exceeded("evaluation", timeout) from exc
    values, files = outcome
    note_library_reads(files)
    return values


# Sentinel distinguishing "no default supplied" from a caller passing ``None`` as
# the default (``None`` is a legitimate empty-pipeline substitute).
_NO_DEFAULT = object()


async def run_jq_first(
    expression: str,
    payload: Any,
    *,
    default: Any = _NO_DEFAULT,
    prelude: str = "",
    variables: dict[str, Any] | None = None,
) -> Any:
    """Compile (cached per worker) and evaluate ``expression`` over ``payload`` in a compute worker.

    Bounded by ``JQ_TIMEOUT_SECONDS`` (the worker is killed past it and
    :class:`~tai42_kit.utils.data.jq_errors.JqBudgetExceededError` raises); a program heavier than
    ``JQ_COMPILED_CACHE_BYTES`` raises :class:`~tai42_kit.utils.data.jq_errors.JqCacheBoundError`; returns
    the first emitted value.

    ``variables`` predeclares named jq variables: each key ``k`` is readable as ``$k`` in
    the expression, bound to its value delivered per call through the evaluation envelope.
    An expression referencing an undeclared ``$name`` fails loudly at compile
    (:class:`~tai42_kit.utils.data.jq_errors.JqCompileError`, jq: not defined), so a caller that omits a variable the
    expression needs never silently degrades. The compile is cached on the variable NAMES,
    so repeated calls with the same names and different VALUES reuse the one compiled
    program. Every program also reads ``$current_user``, the id of the account the run acts as or null; a caller never
    passes it (a plain ``ValueError``).

    On an empty pipeline: returns ``default`` when one was supplied, else raises
    :class:`~tai42_kit.utils.data.jq_errors.JqNoOutputError` — never silently ``None`` (an
    empty pipeline is distinct from a real ``None`` result).
    """
    values = await _evaluate(expression, payload, prelude, variables or {}, 1)
    if values:
        return values[0]
    if default is _NO_DEFAULT:
        raise JqNoOutputError("jq expression produced no output (empty pipeline)")
    return default


async def run_jq_bounded(
    expression: str,
    payload: Any,
    limit: int,
    *,
    prelude: str = "",
    variables: dict[str, Any] | None = None,
    functions: Iterable[FunctionText] = (),
) -> list[Any]:
    """Compile (cached per worker) and evaluate ``expression`` over ``payload`` in a compute worker.

    Bounded by ``JQ_TIMEOUT_SECONDS``; returns AT MOST ``limit + 1`` emitted values: the count
    travels in the evaluation envelope and the program itself stops its stream after that many
    values. ``variables`` behaves exactly as in :func:`run_jq_first`, ``functions`` as in :func:`compile_check`.

    For a caller that must enforce an exact emit count: it passes its allowed count as
    ``limit`` and reads ``len(result) > limit`` as "emitted too many". The extra slot
    lets an over-emit be distinguished from an exact ``limit`` without ever
    materializing the full stream. The bound is on the NUMBER of values taken (at most
    ``limit + 1``); a single value's size is bounded only by the timeout, not by
    ``limit``. ``limit`` must be positive (a caller's misuse raises a plain ``ValueError``). Same
    budget semantics as :func:`run_jq_first`.
    """
    if limit < 1:
        raise ValueError(f"run_jq_bounded limit must be positive, got {limit}")
    return await _evaluate(expression, payload, prelude, variables or {}, limit + 1, functions)
