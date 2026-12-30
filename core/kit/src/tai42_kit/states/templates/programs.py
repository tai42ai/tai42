"""The compile of a state template's jq program bodies, each rendered through the renderer its caller gives.

Every ``check`` / ``template_jq`` / ``reconcile`` body, by id or inline, is rendered as the runtime
renders it before it runs, then compiled with the named jq variables its evaluator binds
(:data:`DECLARATIONS_CHECK_VARIABLES`, :data:`RECONCILE_JQ_VARIABLES`), in the view of the jq library
its caller binds. The template save renders each body as stored; a stored-text write renders each body
with its new content standing in for the text wherever the body reads it, so both judge a body by the
one rule. A restore compiles only the bodies that read no stored text: a body that reads one is
rendered and compiled where it runs.
Needs the kit's ``jq`` extra.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tai42_contract.states.errors import TemplateValidationError
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.template import TemplatedText, TemplateRenderError

from tai42_kit.states.template_jq import TemplateJqCompileError, compile_template_jq
from tai42_kit.states.templates.model import StateTemplate
from tai42_kit.template.stored_names import reads_stored_text
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_util import compile_check

# The named jq variables a declarations ``check`` may reference: ``$parameters`` — the
# attachment's effective parameters (defaults overlaid by supplied values), bound at the
# attach seam that evaluates the check. An author's check compiles at upload with these
# names, so every evaluator binds the same set.
DECLARATIONS_CHECK_VARIABLES: tuple[str, ...] = ("parameters",)

# The named jq variables every reconcile program reads beside its ``.``: ``$parameters`` the
# attachment's effective parameters, ``$declarations`` the declarations the update writes,
# ``$previous`` the declarations before it.
RECONCILE_CONTEXT_VARIABLES: tuple[str, ...] = ("parameters", "declarations", "previous")

# The named jq variables of each reconcile program, by the program's label. ``.`` is the record's
# attached subtree for ``orphans`` and ``close``, and the close input for ``input check``; ``close``
# also reads ``$orphan``, one item ``orphans`` returned, and ``$input``, the admitted close input.
# A program compiles at upload with its label's names, so every evaluator binds the same set.
RECONCILE_JQ_VARIABLES: dict[str, tuple[str, ...]] = {
    "orphans": RECONCILE_CONTEXT_VARIABLES,
    "input check": RECONCILE_CONTEXT_VARIABLES,
    "close": (*RECONCILE_CONTEXT_VARIABLES, "orphan", "input"),
}

#: Renders one program body to its jq text, raising :class:`TemplateRenderError` for a body that cannot be rendered.
ProgramRender = Callable[[TemplatedText], Awaitable[str]]

#: Whether a program body is compiled by the caller's judgment.
_Judged = Callable[[TemplatedText], bool]


def _every_body(_text: TemplatedText) -> bool:
    return True


def _reads_no_stored_text(text: TemplatedText) -> bool:
    return not reads_stored_text(text)


async def compile_programs(template: StateTemplate | StateTemplateDocument, render: ProgramRender) -> None:
    """Render through ``render`` and compile every program body of ``template``.

    A body that cannot be rendered, or whose rendered jq the jq compile check refuses, raises
    :class:`TemplateValidationError` naming the template and the program; any other failure
    ``render`` raises propagates as itself.
    """
    await _compile_declarations_check(template, render, _every_body)
    await _compile_template_jq(template, render, _every_body)
    await _compile_reconcile(template, render, _every_body)


async def compile_programs_reading_no_stored_text(
    template: StateTemplate | StateTemplateDocument, render: ProgramRender
) -> None:
    """:func:`compile_programs` of the program bodies of ``template`` that read no stored text.

    The ``template_jq`` section compiles only when none of its programs reads a stored text, since the
    sibling prelude needs every input body. A body that reads one is left to its use.
    """
    await _compile_declarations_check(template, render, _reads_no_stored_text)
    await _compile_template_jq(template, render, _reads_no_stored_text)
    await _compile_reconcile(template, render, _reads_no_stored_text)


async def _compile_declarations_check(
    template: StateTemplate | StateTemplateDocument, render: ProgramRender, judged: _Judged
) -> None:
    if template.declarations is None or template.declarations.check is None:
        return
    if not judged(template.declarations.check):
        return
    try:
        rendered = await render(template.declarations.check)
    except TemplateRenderError as exc:
        raise TemplateValidationError(f"template {template.name!r} declarations check {exc}") from exc
    try:
        await compile_check(rendered, variables=DECLARATIONS_CHECK_VARIABLES)
    except JqProgramError as exc:
        raise TemplateValidationError(f"template {template.name!r} declarations check is refused: {exc}") from exc


async def _render_program_body(
    template: StateTemplate | StateTemplateDocument, program_name: str, text: TemplatedText, render: ProgramRender
) -> str:
    try:
        return await render(text)
    except TemplateRenderError as exc:
        raise TemplateValidationError(f"template {template.name!r} template_jq {program_name!r} {exc}") from exc


async def _compile_template_jq(
    template: StateTemplate | StateTemplateDocument, render: ProgramRender, judged: _Judged
) -> None:
    """Compile the ``template_jq`` section by the kit's rule, when ``judged`` takes every program body.

    Every program is rendered, because the sibling prelude needs each input body, then compiled
    by :func:`~tai42_kit.states.template_jq.compile_template_jq`.
    """
    programs = template.template_jq or {}
    if not all(judged(p.jq) for p in programs.values()):
        return
    rendered = {name: await _render_program_body(template, name, p.jq, render) for name, p in programs.items()}
    try:
        await compile_template_jq(programs, rendered)
    except TemplateJqCompileError as exc:
        raise TemplateValidationError(f"template {template.name!r} {template_jq_refusal(exc)}") from exc


async def _compile_reconcile(
    template: StateTemplate | StateTemplateDocument, render: ProgramRender, judged: _Judged
) -> None:
    reconcile = template.reconcile
    if reconcile is None:
        return
    programs = [("orphans", reconcile.orphans), ("close", reconcile.close)]
    if reconcile.input is not None and reconcile.input.check is not None:
        programs.append(("input check", reconcile.input.check))
    for label, text in programs:
        if not judged(text):
            continue
        try:
            rendered = await render(text)
        except TemplateRenderError as exc:
            raise TemplateValidationError(f"template {template.name!r} reconcile {label} {exc}") from exc
        try:
            await compile_check(rendered, variables=RECONCILE_JQ_VARIABLES[label])
        except JqProgramError as exc:
            raise TemplateValidationError(f"template {template.name!r} reconcile {label} is refused: {exc}") from exc


def template_jq_refusal(exc: TemplateJqCompileError) -> str:
    """The refusal of a ``template_jq`` program the jq compile check refuses: its name, then the refusal's message."""
    return f"template_jq {exc.program!r} is refused: {exc}"


__all__ = [
    "DECLARATIONS_CHECK_VARIABLES",
    "RECONCILE_CONTEXT_VARIABLES",
    "RECONCILE_JQ_VARIABLES",
    "ProgramRender",
    "compile_programs",
    "compile_programs_reading_no_stored_text",
    "template_jq_refusal",
]
