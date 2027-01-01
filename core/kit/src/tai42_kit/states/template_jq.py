"""What a state template's ``template_jq`` program gives, once it is resolved and rendered.

The module compiles a template's programs as the platform accepts them, picks a program by name
and purpose among the candidate templates, builds the template's sibling input-program prelude,
checks a call against the program's declared ``params``, reads the record document at the
attachment path, evaluates the program and, for an ``update`` program, checks the op batch and
rebases each op under the attachment path. How a caller finds the candidates, renders a
template and reads the record is the caller's.
"""

from __future__ import annotations

import heapq
import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Final, Literal

from tai42_contract.jq_library import FunctionText
from tai42_contract.states import StateTemplateJq
from tai42_contract.states.errors import StateNotFoundError, ValueValidationError

from tai42_kit.compute import compute_pool
from tai42_kit.states.jq_call_rename import rename_calls
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_library import refuse_reserved_variables
from tai42_kit.utils.data.jq_names import read_names
from tai42_kit.utils.data.jq_reads import handed_variables, narrowed
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.free_calls import free_calls
from tai42_kit.utils.data.jq_reads.tokens import tokenize
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first
from tai42_kit.utils.data.jq_worker import is_empty_expression

# The named jq variables a ``template_jq`` program body may reference beyond its own call
# input: the attachment's effective ``$parameters`` and its ``$declarations``.
MEMBER_JQ_VARIABLES: tuple[str, ...] = ("parameters", "declarations")

# The prefix of every template program's def name, an input program being the sibling ``<prefix><name>``, and of the
# values of the functions of an attachment (:func:`attachment_functions`), which no template program names.
TEMPLATE_PROGRAM_PREFIX = "tjq_"

# The jq variable that holds the records of the states a program may read, by state name.
STATES_VARIABLE_NAME: Final = "states"


def program_variables(purpose: Literal["input", "update"]) -> tuple[str, ...]:
    """The jq variable names a program of ``purpose`` is compiled and evaluated with, in the order its values bind.

    An input program's declared params ride the single ``$params`` object; an update program
    reads the adapter's input as ``$input``.
    """
    return (*MEMBER_JQ_VARIABLES, "params") if purpose == "input" else (*MEMBER_JQ_VARIABLES, "input")


def _input_def(function: str, jq: str) -> str:
    """The def ``def <function>($params): <jq>;`` of an input program, called as ``<function>({…})``.

    Always arity one, the declared params delivered as the single ``$params`` object
    (``{}`` when the program declares none). ``jq`` is the input program's RENDERED body
    text, followed by two line ends before the def's ``;``. A trailing ``#`` comment in the
    body may end in a backslash, which carries the comment on past the first line end; the
    second line end follows no backslash, so it closes the comment and leaves the def's ``;``
    and the defs after it intact for every body jq compiles alone.
    """
    return f"def {function}($params): {jq}\n\n;"


# A sibling's name anywhere in a body, as a whole jq token.
_SIBLING_NAME_RE = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(TEMPLATE_PROGRAM_PREFIX)}([A-Za-z0-9_]+)")


@lru_cache(maxsize=1024)
def _sibling_calls(name: str, body: str) -> frozenset[str]:
    """The names of the sibling programs ``body``, the program ``name``, calls as ``tjq_<name>(…)``.

    A name in a comment, in a string's text or as a field is no call, nor is a def's own. In a body
    the tokenizer does not read, every name spelled like a sibling's counts.
    """
    try:
        calls = free_calls(tokenize(_input_def(TEMPLATE_PROGRAM_PREFIX + name, body))[:-1])
    except UnboundedProgramError:
        return frozenset(_SIBLING_NAME_RE.findall(body))
    return frozenset(
        call.removeprefix(TEMPLATE_PROGRAM_PREFIX).removesuffix("/1")
        for call in calls
        if call.startswith(TEMPLATE_PROGRAM_PREFIX) and call.endswith("/1")
    )


def input_order(rendered_inputs: Mapping[str, str]) -> list[str]:
    """A deterministic dependency-first ordering of input-program names.

    Keyed on each program's RENDERED body text: a program that calls a sibling as
    ``tjq_<name>(…)`` is emitted AFTER it (jq resolves names backward only); among the programs ready at a step the
    smallest name goes first. A reference cycle — which jq cannot express — appends the remaining
    names sorted, so the compile fails loudly at validation rather than silently.

    Every body is read whole, holding the GIL.
    """
    siblings = set(rendered_inputs)
    dependents: dict[str, list[str]] = {name: [] for name in siblings}
    pending: dict[str, int] = {}
    for name, body in rendered_inputs.items():
        refs = (_sibling_calls(name, body) & siblings) - {name}
        pending[name] = len(refs)
        for ref in refs:
            dependents[ref].append(name)
    ready = [name for name, count in pending.items() if count == 0]
    heapq.heapify(ready)
    ordered: list[str] = []
    while ready:
        name = heapq.heappop(ready)
        ordered.append(name)
        for dependent in dependents[name]:
            pending[dependent] -= 1
            if pending[dependent] == 0:
                heapq.heappush(ready, dependent)
    if len(ordered) < len(siblings):
        ordered.extend(sorted(siblings - set(ordered)))
    return ordered


def sibling_prelude(rendered_inputs: Mapping[str, str], order: Sequence[str]) -> str:
    """The ``def tjq_<name>($params): <jq>;`` sibling declarations in ``order`` (dependency-first).

    The prelude of a program's jq at compile and at evaluation, so a call of a sibling input
    program resolves. An input program whose body is the empty jq program declares no def: a def with no body is
    no jq, and the program's own compile refuses the empty body, named for that program.
    """
    return "".join(
        f"{_input_def(TEMPLATE_PROGRAM_PREFIX + name, rendered_inputs[name])} "
        for name in order
        if not is_empty_expression(rendered_inputs[name])
    )


def _program_function(attachment: str, name: str) -> str:
    """The name of the function that runs the input program ``name`` of ``attachment``."""
    return f"{TEMPLATE_PROGRAM_PREFIX}_{attachment}__program__{name}"


def _value_name(attachment: str, variable: str) -> str:
    """The name of the value of ``attachment`` its programs read as ``$<variable>``."""
    return f"{TEMPLATE_PROGRAM_PREFIX}_{attachment}__{variable}"


def attachment_functions(
    *,
    state: str,
    template: str,
    path: Sequence[str],
    declarations: Mapping[str, Any],
    parameters: Mapping[str, Any],
    programs: Mapping[str, str],
    owner: str | None = None,
) -> list[FunctionText]:
    """The jq library functions of the template ``template`` attached at ``path`` on ``state``, two per program.

    ``programs`` holds the RENDERED body of each input-purpose program by name. The function
    ``tjq_<state>__<template>__<name>($params)`` gives what the program gives for ``$params`` over the attachment's
    part of the state's record, read from ``$states`` (:data:`STATES_VARIABLE_NAME`), whatever its caller's ``.`` is.
    It calls ``tjq__<state>__<template>__program__<name>($params)``, which runs the program over its ``.`` with the
    attachment's ``declarations`` and ``parameters`` bound, each sibling ``tjq_<name>`` the program calls being that
    sibling's function of this attachment. That function carries the two as its values, by the names
    ``tjq__<state>__<template>__declarations`` and ``tjq__<state>__<template>__parameters``; its text holds the names
    alone. A ``-`` in the state's or the template's name is spelled ``_``. ``owner`` is the template's owner, in whose
    view of the library the programs' calls are read; the calls between the functions of one attachment, all of one
    source, are asked of no view.

    jq places an error of a program in its function's text: a line of the program is the line typed, and so is the
    column, but after a renamed call on its line; on the program's first line the columns count past the function's
    head, which names the values and holds nothing of them.
    """
    attachment = f"{state}__{template}".replace("-", "_")
    bodies = {name: _program_function(attachment, name) for name in programs}
    renames = {TEMPLATE_PROGRAM_PREFIX + name: body for name, body in bodies.items()}
    given = {"declarations": declarations, "parameters": parameters}
    values = {_value_name(attachment, variable): value for variable, value in given.items()}
    bound = "".join(f"${_value_name(attachment, variable)} as ${variable} | " for variable in given)
    record = f"${STATES_VARIABLE_NAME}" + "".join(f"[{json.dumps(step)}]" for step in (state, *path))
    source = f"template {template!r} on state {state!r}"
    functions: list[FunctionText] = []
    for name, jq in programs.items():
        body, handle = bodies[name], f"{TEMPLATE_PROGRAM_PREFIX}{attachment}__{name}"
        functions += [
            FunctionText(body, 1, _input_def(body, bound + _renamed(jq, renames)), source, owner, values),
            FunctionText(handle, 1, _input_def(handle, f"{record} | {body}($params)"), source, owner),
        ]
    return functions


def _renamed(jq: str, renames: Mapping[str, str]) -> str:
    """``jq`` with its sibling calls renamed; as it is where it cannot be read, which a program calling it is told."""
    try:
        return rename_calls(jq, renames)
    except UnboundedProgramError:
        return jq


class TemplateJqCompileError(JqProgramError):
    """A ``template_jq`` program that is refused at its compile; ``program`` names it, the message is the refusal's."""

    def __init__(self, program: str, cause: JqProgramError) -> None:
        """Name the ``program`` that failed and carry ``cause``'s jq message."""
        super().__init__(str(cause))
        self.program = program


async def compile_template_jq(programs: Mapping[str, StateTemplateJq], bodies: Mapping[str, str]) -> None:
    """Compile every program of a ``template_jq`` section as the platform accepts it.

    ``bodies`` holds each program's RENDERED body text by name; each program compiles with its
    purpose's variables (:func:`program_variables`) and ``$states`` predeclared, since a jq library
    function it calls may read ``$states``. The INPUT-purpose programs
    compile first, dependency-first (:func:`input_order`), each with the sibling defs up to and
    including its own as its prelude: the defs before it are already proven, so a body that does
    not compile — as the program or as its sibling def — fails its own program, never a sibling.
    Every other program then compiles over the full sibling prelude (:func:`sibling_prelude`),
    as its evaluation runs it. A reference cycle among input programs (which jq cannot express)
    fails the compile. A program that names a variable under :data:`TEMPLATE_PROGRAM_PREFIX`, in a string or a
    comment too, is refused whatever library is bound: such a name is a value of an attachment's functions. The first
    program refused raises :class:`TemplateJqCompileError` naming it, chained to the refusal.
    """
    inputs = {name: bodies[name] for name, p in programs.items() if p.purpose == "input"}
    order = await compute_pool().run(input_order, inputs, timeout=jq_settings().timeout_seconds)
    for position, name in enumerate(order):
        await _compile_program(name, bodies[name], sibling_prelude(inputs, order[: position + 1]), "input")
    prelude = sibling_prelude(inputs, order)
    for name, program in programs.items():
        if program.purpose != "input":
            await _compile_program(name, bodies[name], prelude, program.purpose)


async def _compile_program(name: str, body: str, prelude: str, purpose: Literal["input", "update"]) -> None:
    """Compile one program's ``body`` over ``prelude``; a failure is a :class:`TemplateJqCompileError` naming it."""
    try:
        refuse_reserved_variables(body, (TEMPLATE_PROGRAM_PREFIX,))
        await compile_check(body, prelude=prelude, variables=(*program_variables(purpose), STATES_VARIABLE_NAME))
    except JqProgramError as exc:
        raise TemplateJqCompileError(name, exc) from exc


def select_template_jq(
    state: str, name: str, purpose: str, candidates: Sequence[tuple[str, Mapping[str, StateTemplateJq]]]
) -> tuple[int, str]:
    """Pick the program a ``template_jq`` reference ``name`` names among ``candidates``.

    ``candidates`` are ``(template name, its programs by name)`` pairs; returns ``(index of the
    declaring candidate, program name)``. A QUALIFIED ``<template>.<name>`` picks that template's
    program — a template not among the candidates, or one that declares no such program, is a
    :class:`StateNotFoundError`. An UNQUALIFIED name picks the one candidate that declares it —
    none is a :class:`StateNotFoundError`, two or more a :class:`ValueValidationError` (the caller
    qualifies it). A program whose purpose is not ``purpose`` is a :class:`ValueValidationError`.
    """
    if "." in name:
        template_name, program_name = name.split(".", 1)
        matches = [i for i, (candidate, _programs) in enumerate(candidates) if candidate == template_name]
        if not matches:
            raise StateNotFoundError(f"template {template_name!r} is not attached on state {state!r}")
        if program_name not in candidates[matches[0]][1]:
            raise StateNotFoundError(
                f"template {template_name!r} attached on state {state!r} declares no template_jq {program_name!r}"
            )
    else:
        program_name = name
        matches = [i for i, (_candidate, programs) in enumerate(candidates) if name in programs]
        if not matches:
            raise StateNotFoundError(f"no template_jq {name!r} on any template attached on state {state!r}")
        if len(matches) > 1:
            templates = ", ".join(sorted(candidates[i][0] for i in matches))
            raise ValueValidationError(
                f"template_jq {name!r} is declared by more than one template attached on state {state!r} "
                f"({templates}); qualify it as <template>.{name}"
            )
    index = matches[0]
    actual = candidates[index][1][program_name].purpose
    if actual != purpose:
        raise ValueValidationError(
            f"template_jq {program_name!r} on template {candidates[index][0]!r} has purpose {actual!r}, "
            f"needs {purpose!r}"
        )
    return index, program_name


def record_subtree(data: Mapping[str, Any] | None, path: Sequence[str]) -> dict[str, Any]:
    """The record document at an attachment's ``path`` — the subtree a template's jq programs operate over.

    ``.`` of a program. No record (``None``), an absent node or a non-object node reads as ``{}``.
    """
    node: Any = data
    for seg in path:
        if not isinstance(node, Mapping):
            return {}
        node = node.get(seg)
    return dict(node) if isinstance(node, Mapping) else {}


def rebase_op(op: Any, path: Sequence[str]) -> dict[str, Any]:
    """One template-relative op with its ``path``, and its guard's, rebased under the attachment ``path``.

    So an update program (like a fill) authors its ops in its own coordinates. A
    malformed op is a loud refusal; a malformed guard is left as it is, for the op's own check.
    """
    if not isinstance(op, dict) or not isinstance(op.get("path"), list):
        raise ValueValidationError(f"a template op must be an object carrying a list path, got {op!r}")
    rebased = {**op, "path": [*path, *op["path"]]}
    guard = op.get("guard")
    if isinstance(guard, dict) and isinstance(guard.get("path"), list):
        rebased["guard"] = {**guard, "path": [*path, *guard["path"]]}
    return rebased


@dataclass(frozen=True, slots=True)
class BoundProgram:
    """A resolved ``template_jq`` program bound to one attachment: what its evaluation needs and nothing else."""

    template: str
    """The declaring template's name."""
    name: str
    """The program's name."""
    params: list[str]
    """The program's declared params, shown as this list in a refusal."""
    body: str
    """The program's RENDERED jq."""
    prelude: str
    """The template's sibling input-program prelude."""
    path: list[str]
    """The attachment path."""
    parameters: Mapping[str, Any]
    """The attachment's effective parameters, bound as ``$parameters``."""
    declarations: Mapping[str, Any]
    """The attachment's declarations, bound as ``$declarations``."""


# The caller's read of the subject's record document; ``None`` when the subject has no record.
RecordData = Callable[[], Awaitable[Mapping[str, Any] | None]]


async def evaluate_input_program(program: BoundProgram, args: Mapping[str, Any], record: RecordData) -> Any:
    """The value an ``input`` program gives for ``args`` over the subject's record.

    ``args`` carries exactly the declared ``params`` (a value may be null), bound as the single
    ``$params`` object; a missing or undeclared key is a :class:`ValueValidationError` raised before
    the record is read. The jq runs over the record's subtree at the attachment path with
    ``$parameters``, ``$declarations`` and ``$params`` bound and the sibling prelude prepended.
    """
    missing = sorted(set(program.params) - set(args))
    unknown = sorted(set(args) - set(program.params))
    if missing or unknown:
        raise ValueValidationError(
            f"template_jq {program.name!r} on template {program.template!r} takes params {program.params}"
            + (f", missing {missing}" if missing else "")
            + (f", got unknown {unknown}" if unknown else "")
        )
    subtree = record_subtree(await record(), program.path)
    variables = dict(
        zip(program_variables("input"), (program.parameters, program.declarations, dict(args)), strict=True)
    )
    return await _evaluate(program, subtree, variables)


async def derive_update_ops(program: BoundProgram, input_: Any, record: RecordData) -> list[dict[str, Any]]:
    """The op batch an ``update`` program authors for ``input_``, rebased under the attachment path.

    When the program DECLARES ``params`` they are the contract for its input: ``input_`` must be an
    object carrying exactly those keys (a value may be null) — a non-object, a missing or an
    undeclared key is a :class:`ValueValidationError` raised before the record is read; a program
    that declares none takes any ``input_``. The jq runs over the record's subtree at the
    attachment path with ``$parameters``, ``$declarations`` and ``$input`` bound and the sibling
    prelude prepended; a result that is not a list, or an op that is not an object carrying a list
    ``path``, is a :class:`ValueValidationError`.
    """
    if program.params:
        if not isinstance(input_, dict):
            raise ValueValidationError(
                f"template_jq {program.name!r} on template {program.template!r} declares params "
                f"{program.params}, so its input must be an object, got {type(input_).__name__}"
            )
        missing = sorted(set(program.params) - set(input_))
        unknown = sorted(set(input_) - set(program.params))
        if missing or unknown:
            raise ValueValidationError(
                f"template_jq {program.name!r} on template {program.template!r} declares params {program.params}"
                + (f", input missing {missing}" if missing else "")
                + (f", input has undeclared {unknown}" if unknown else "")
            )
    subtree = record_subtree(await record(), program.path)
    variables = dict(zip(program_variables("update"), (program.parameters, program.declarations, input_), strict=True))
    result = await _evaluate(program, subtree, variables)
    if not isinstance(result, list):
        raise ValueValidationError(
            f"template_jq {program.name!r} on template {program.template!r} is an update program, so its jq must "
            f"return an op batch (a list of ops), got {type(result).__name__}"
        )
    return [rebase_op(op, program.path) for op in result]


async def _evaluate(program: BoundProgram, subtree: dict[str, Any], variables: dict[str, Any]) -> Any:
    """``program``'s first value over ``subtree``; a :class:`JqProgramError` is the author's refusal naming it.

    The run is handed only what the program, with the sibling and jq library defs it calls, reads: the fields
    of the subtree and of each variable it reads, a variable it never names bound to null. A program the reader
    cannot read is handed the subtree and the variables whole. Any other fault of the run (the compute pool's)
    propagates unwrapped.
    """
    try:
        (reads,) = await read_names([program.prelude + program.body], fields=None, variables=tuple(variables))
        return await run_jq_first(
            program.body,
            narrowed(subtree, reads.document),
            prelude=program.prelude,
            variables=handed_variables(variables, reads),
        )
    except JqProgramError as exc:
        raise ValueValidationError(
            f"template_jq {program.name!r} on template {program.template!r} failed to evaluate: {exc}"
        ) from exc
