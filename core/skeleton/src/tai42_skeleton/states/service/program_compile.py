"""The compile of a state template's jq program bodies, each rendered through the renderer its caller gives.

Every ``check`` / ``template_jq`` / ``reconcile`` body, by id or inline, is rendered as the runtime
renders it before it runs, then compiled. The template save renders each body as stored; a
stored-text write renders each body with its new content standing in for the text wherever the body
reads it, so both judge a body by the one rule. A backup restore compiles only the bodies that read no
stored text: a body that reads one is rendered and compiled where it runs, as its user. Every compile
composes with the jq library, whose files render as the acting principal; a refusal met at a text out of
that principal's reach is one the stored-text write, the library write and the restore leave to its use
(:func:`judged_at_use`), so no restore row is lost to the restorer's reach.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tai42_contract.states.errors import TemplateValidationError
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.template import TemplatedText, TemplateNotFoundError, TemplateRenderError
from tai42_kit.states.template_jq import TemplateJqCompileError, compile_template_jq
from tai42_kit.utils.data.jq_errors import JqLibraryError, JqProgramError
from tai42_kit.utils.data.jq_util import compile_check
from tai42_kit.utils.render import SchemaBodyError

from tai42_skeleton.states.templates import DECLARATIONS_CHECK_VARIABLES, RECONCILE_JQ_VARIABLES, StateTemplate
from tai42_skeleton.states.templates.jq import template_jq_refusal
from tai42_skeleton.template.stored_names import reads_stored_text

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

    A body that cannot be rendered, or whose rendered jq does not compile, raises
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


def judged_at_use(exc: TemplateValidationError | SchemaBodyError | JqLibraryError) -> bool:
    """Whether the refusal ``exc`` met a stored text out of the acting principal's reach.

    ``exc`` is a program body's compile refusal, a by-id ``schema`` fragment's resolution refusal or the jq
    library's refusal of a file that does not render. A text
    out of reach answers as one not stored, so the two are one answer: a refusal with that answer at any link
    of its ``__cause__`` chain, whichever layers raised over it, is not judged here but where it renders, as
    its user, and its failure there is loud.
    """
    seen: set[int] = set()
    cause = exc.__cause__
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, TemplateNotFoundError):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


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
    if template.reconcile is None:
        return
    for label, text in (
        ("orphans", template.reconcile.orphans),
        ("close", template.reconcile.close),
        ("resolutions", template.reconcile.resolutions),
    ):
        if not judged(text):
            continue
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


__all__ = ["ProgramRender", "compile_programs", "compile_programs_reading_no_stored_text", "judged_at_use"]
