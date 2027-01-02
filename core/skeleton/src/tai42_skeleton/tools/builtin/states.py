"""The builtin subject-state tools: read, replace, merge, apply ops, and apply a named program.

The five tools are ``state_read``, ``state_replace``, ``state_merge``, ``state_apply`` and
``state_apply_program``.

LLM-facing shims over the door-agnostic ``tai42_app.states`` facet that let an agent read and write
the calling subject's document.

A *state* is a declared JSON document, one per *subject*
(``{target_kind, target_name, kind, key}``). These tools take an OPTIONAL
``subject``:

* a full ``{target_kind, target_name, kind, key}`` object addresses one subject
  outright and overrides the ambient context;
* a ``{kind, key}`` object takes its target from the door's ambient context;
* omitted, the subject is resolved entirely from the ambient context — the
  candidate the door knows for the state's ``default_subject_kind`` — so a
  conversation turn or a hook fire writes the subject it is already about without
  the agent naming it.

The platform's subject resolver (``tai42_app.states.resolve_subject``) applies these rules: with
no subject in scope (an explicit ``{kind, key}`` or an omitted subject and no ambient context),
or a subject that does not validate, the tool raises loudly rather than writing an unaddressed
record.

Write provenance follows the platform's chokepoint discipline: each tool
supplies ONLY what it knows — its own name as ``consumer``, the run's session as
``run_id``, the ``op_id`` (for ``state_apply`` and ``state_apply_program``) and the applied
program's name (for ``state_apply_program``) — in a
:class:`~tai42_contract.states.WriteOrigin`. The ``door``, ``actor`` and
``turn_id`` are stamped by the facet from the ambient context, never here, so the
audit ledger cannot be forged by the tool.

Like every builtin the module is opt-in: a deployment names it in a manifest
``tools[].module`` entry to register the five tools.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.states import WriteOrigin
from tai42_contract.tools import current_tool_invocation

from tai42_skeleton.tools.attribution import get_run_attribution

# The five tools return a record view / apply result as a JSON object, or ``None``
# (a ``state_read`` miss). A permissive wrap schema surfaces EVERY shape — a dict or
# a null — in ``result.data``: the server wraps it as ``{"result": <value>}`` and the
# client unwraps it back (a dict stays a dict, a null stays a null), mirroring the
# ``ask`` builtin's answer schema.
_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"result": {"title": "Result"}},
    "x-fastmcp-wrap-result": True,
}


def _origin(op_id: str | None = None, meta: dict[str, Any] | None = None) -> WriteOrigin:
    """The consumer-only :class:`WriteOrigin` a state tool supplies.

    Carries the invoked tool's name as ``consumer``, the ambient run's ``session_id`` as ``run_id``
    when a run is attributed, the caller's ``op_id`` and the tool's own ``meta``.
    ``door``/``actor``/``turn_id`` are absent — the facet stamps them from the ambient context,
    never the tool.
    """
    invocation = current_tool_invocation()
    attribution = get_run_attribution()
    return WriteOrigin(
        consumer=invocation.tool_name if invocation is not None else None,
        meta=meta,
        run_id=attribution.session_id if attribution is not None else None,
        op_id=op_id,
    )


@tai42_app.tools.tool(output_schema=_RESULT_SCHEMA, tags={"states"})
async def state_read(state: str, subject: dict[str, Any] | None = None) -> Any:
    """Read the calling subject's document for a state.

    Args:
        state: The declared state's name.
        subject: The subject to address. A full
            ``{target_kind, target_name, kind, key}`` object addresses one subject
            outright; a ``{kind, key}`` object takes its target from the ambient
            context; omit it to resolve the subject entirely from the ambient context
            (the candidate the door knows for the state's ``default_subject_kind``).

    Returns:
        The record — ``{state, subject, data, seq, canonical_subject, folded_from}`` —
        or ``null`` when no record exists for the subject.

    Raises:
        SubjectRefusedError: No subject is in scope, or the subject is undeclared,
            empty-keyed, or an unknown/target-mismatched person.
        RecordOutOfReachError: No state stands under ``state`` in the caller's reach.
        StatesNotConfiguredError: The states component's database is unbound.
    """
    resolved = await tai42_app.states.resolve_subject(state, subject)
    record = await tai42_app.states.read(state, resolved)
    return record.model_dump(mode="json") if record is not None else None


@tai42_app.tools.tool(output_schema=_RESULT_SCHEMA, tags={"states"})
async def state_replace(state: str, data: dict[str, Any], subject: dict[str, Any] | None = None) -> Any:
    """Replace the calling subject's whole document for a state.

    Args:
        state: The declared state's name.
        data: The new document — a JSON object validated against the state's effective
            schema. It replaces the subject's document entirely.
        subject: The subject to address; see ``state_read``.

    Returns:
        The new record after the replace.

    Raises:
        ValueValidationError: ``data`` is not a JSON object or fails the schema.
        SubjectRefusedError: No subject is in scope, or the subject is refused.
        RecordOutOfReachError: No state stands under ``state`` in the caller's reach.
        StatesNotConfiguredError: The states component's database is unbound.
    """
    resolved = await tai42_app.states.resolve_subject(state, subject)
    record = await tai42_app.states.replace(state, resolved, data, origin=_origin())
    return record.model_dump(mode="json")


@tai42_app.tools.tool(output_schema=_RESULT_SCHEMA, tags={"states"})
async def state_merge(state: str, patch: dict[str, Any], subject: dict[str, Any] | None = None) -> Any:
    # jscpd:ignore-start — a model reads the merge's description alone, so it names its own refusals in full
    """Shallow-merge a patch into the calling subject's document for a state.

    Args:
        state: The declared state's name.
        patch: A JSON object whose top-level keys are set on the subject's document
            (one ``set`` op per key); existing keys not named are left untouched.
        subject: The subject to address; see ``state_read``.

    Returns:
        The new record after the merge.

    Raises:
        ValueValidationError: ``patch`` is not a JSON object or the result fails the
            schema.
        SubjectRefusedError: No subject is in scope, or the subject is refused.
        RecordOutOfReachError: No state stands under ``state`` in the caller's reach.
        StatesNotConfiguredError: The states component's database is unbound.
    """
    # jscpd:ignore-end — the scan reads on from here
    resolved = await tai42_app.states.resolve_subject(state, subject)
    record = await tai42_app.states.merge(state, resolved, patch, origin=_origin())
    return record.model_dump(mode="json")


@tai42_app.tools.tool(output_schema=_RESULT_SCHEMA, tags={"states"})
async def state_apply(
    state: str,
    ops: list[dict[str, Any]],
    subject: dict[str, Any] | None = None,
    op_id: str | None = None,
) -> Any:
    # jscpd:ignore-start — a model reads the apply's description alone, so it names its own refusals in full
    """Apply a batch of path operations to the calling subject's document for a state.

    Args:
        state: The declared state's name.
        ops: The ordered operations, each ``{"op": ..., "path": [...], ...}`` (e.g.
            ``set``/``remove`` and the keyed collection ops). A whole-path write over a
            ``composing`` path is refused before anything is committed.
        subject: The subject to address; see ``state_read``.
        op_id: An optional idempotency key. It holds for one state and one subject: repeated
            there it returns ``applied=false`` and changes nothing, on another state or subject
            it applies.

    Returns:
        The apply result — ``{applied, data, seq, skipped}`` — with the resulting
        document when it applied and the guard-skipped ops otherwise.

    Raises:
        InvalidPathError: ``ops`` is not a list or an op path is malformed.
        RegimeViolationError: An op's shape violates an attached path's regime.
        ValueValidationError: The document fails the schema after the ops.
        SubjectRefusedError: No subject is in scope, or the subject is refused.
        RecordOutOfReachError: No state stands under ``state`` in the caller's reach.
        StatesNotConfiguredError: The states component's database is unbound.
    """
    # jscpd:ignore-end — the scan reads on from here
    resolved = await tai42_app.states.resolve_subject(state, subject)
    result = await tai42_app.states.apply(state, resolved, ops, op_id=op_id, origin=_origin(op_id))
    return result.model_dump(mode="json")


@tai42_app.tools.tool(output_schema=_RESULT_SCHEMA, tags={"states"})
async def state_apply_program(
    state: str,
    program: str,
    input: Any = None,  # noqa: A002 - the tool's published argument, named as the HTTP door's body names it
    subject: dict[str, Any] | None = None,
    op_id: str | None = None,
) -> Any:
    # jscpd:ignore-start — a model reads this description alone, so it tells its ``op_id`` and answer in full
    """Apply a named ``update``-purpose template_jq program to the calling subject's document for a state.

    The tool twin of ``POST …/template-jq/{program}``: the program's jq runs over the record and
    returns the op batch applied through the same chokepoint as ``state_apply``.

    Args:
        state: The declared state's name.
        program: The program's name, or ``<template>.<name>`` when the name is declared by more
            than one of the state's templates.
        input: The program's ``$input``. When the program declares ``params`` it must be an
            object carrying exactly those keys; a program that declares none accepts any value.
        subject: The subject to address; see ``state_read``.
        op_id: An optional idempotency key. It holds for one state and one subject: repeated
            there it returns ``applied=false`` and changes nothing, on another state or subject
            it applies.

    Returns:
        The apply result — ``{name, applied, data, seq, skipped}`` — with the resulting
        document when it applied and the guard-skipped ops otherwise.

    Raises:
        RecordOutOfReachError: No state stands under ``state`` in the caller's reach.
        StateNotFoundError: No attached template declares ``program``.
        ValueValidationError: ``program`` is ambiguous unqualified or has the ``input``
            purpose; ``input`` misses a declared key or carries an undeclared one; the program
            fails to evaluate, returns no op batch, or the document fails the schema after it.
        RegimeViolationError: An op's shape violates an attached path's regime.
        SubjectRefusedError: No subject is in scope, or the subject is refused.
        StatesNotConfiguredError: The states component's database is unbound.
    """
    # jscpd:ignore-end — the scan reads on from here
    resolved = await tai42_app.states.resolve_subject(state, subject)
    result = await tai42_app.states.apply_template_jq(
        state, resolved, program, input, op_id=op_id, origin=_origin(op_id, meta={"template_jq": program})
    )
    return result.model_dump(mode="json")
