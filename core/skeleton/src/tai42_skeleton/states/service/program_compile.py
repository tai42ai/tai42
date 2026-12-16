"""The compile of a state template's jq program bodies, each rendered through the renderer its caller gives.

Every ``check`` / ``template_jq`` / ``reconcile`` body, by id or inline, is rendered as the runtime
renders it before it runs, then compiled. The template save renders each body as stored; a
stored-text write renders each body with its new content standing in for the text wherever the body
reads it, so both judge a body by the one rule.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tai42_contract.states.errors import TemplateValidationError
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.states.template_jq import TemplateJqCompileError, compile_template_jq
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_util import compile_check

from tai42_skeleton.states.templates import DECLARATIONS_CHECK_VARIABLES, RECONCILE_JQ_VARIABLES, StateTemplate
from tai42_skeleton.states.templates.jq import template_jq_refusal

#: Renders one program body to its jq text, raising :class:`TemplateRenderError` for a body that cannot be rendered.
ProgramRender = Callable[[TemplatedText], Awaitable[str]]


async def compile_programs(template: StateTemplate | StateTemplateDocument, render: ProgramRender) -> None:
    """Render through ``render`` and compile every program body of ``template``.

    A body that cannot be rendered, or whose rendered jq does not compile, raises
    :class:`TemplateValidationError` naming the template and the program; any other failure
    ``render`` raises propagates as itself.
    """
    await _compile_declarations_check(template, render)
    await _compile_template_jq(template, render)
    await _compile_reconcile(template, render)


async def _compile_declarations_check(template: StateTemplate | StateTemplateDocument, render: ProgramRender) -> None:
    if template.declarations is None or template.declarations.check is None:
        return
    try:
        rendered = await render(template.declarations.check)
    except TemplateRenderError as exc:
        raise TemplateValidationError(f"template {template.name!r} declarations check {exc}") from exc
    try:
        await compile_check(rendered, variables=DECLARATIONS_CHECK_VARIABLES)
    except JqProgramError as exc:
        raise TemplateValidationError(
            f"template {template.name!r} declarations check is not a valid jq expression: {exc}"
        ) from exc


async def _render_program_body(
    template: StateTemplate | StateTemplateDocument, program_name: str, text: TemplatedText, render: ProgramRender
) -> str:
    try:
        return await render(text)
    except TemplateRenderError as exc:
        raise TemplateValidationError(f"template {template.name!r} template_jq {program_name!r} {exc}") from exc


async def _compile_template_jq(template: StateTemplate | StateTemplateDocument, render: ProgramRender) -> None:
    """Compile the ``template_jq`` section by the kit's rule.

    Every program is rendered, because the sibling prelude needs each input body, then compiled
    by :func:`~tai42_kit.states.template_jq.compile_template_jq`.
    """
    programs = template.template_jq or {}
    rendered = {name: await _render_program_body(template, name, p.jq, render) for name, p in programs.items()}
    try:
        await compile_template_jq(programs, rendered)
    except TemplateJqCompileError as exc:
        raise TemplateValidationError(f"template {template.name!r} {template_jq_refusal(exc)}") from exc


async def _compile_reconcile(template: StateTemplate | StateTemplateDocument, render: ProgramRender) -> None:
    if template.reconcile is None:
        return
    for label, text in (
        ("orphans", template.reconcile.orphans),
        ("close", template.reconcile.close),
        ("resolutions", template.reconcile.resolutions),
    ):
        try:
            rendered = await render(text)
        except TemplateRenderError as exc:
            raise TemplateValidationError(f"template {template.name!r} reconcile {label} {exc}") from exc
        try:
            await compile_check(rendered, variables=RECONCILE_JQ_VARIABLES[label])
        except JqProgramError as exc:
            raise TemplateValidationError(
                f"template {template.name!r} reconcile {label} is not a valid jq expression: {exc}"
            ) from exc


__all__ = ["ProgramRender", "compile_programs"]
