"""The rules an attach's body holds: its path, and its parameter values, declarations and close input.

:func:`validate_attach_path` refuses a path that is not a list of non-empty object keys with
:class:`~tai42_contract.states.errors.AttachConflictError`. An attach supplies parameter values and
declarations for one template; its EFFECTIVE parameters
(:func:`effective_parameters`) are the template's defaults overlaid by the supplied values: the map
an attach stores and the runtime sees. :func:`validate_attach_values` checks each effective value
against its parameter's schema, every no-default parameter supplied, and the declarations against
the template's declarations schema and its optional ``check`` program, loud with
:class:`~tai42_contract.states.errors.TemplateValidationError` on the first failure. The ``check``
is rendered through the renderer the caller gives (:data:`~tai42_kit.states.templates.programs.ProgramRender`)
and evaluated with the effective parameters bound as ``$parameters``.
:func:`validate_reconcile_input` checks the close input of a declarations update against the
template's ``reconcile.input``, its schema and its optional ``check``. Needs the kit's ``jq`` extra
when a template carries a ``check``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import jsonschema
from jsonschema import Draft202012Validator
from tai42_contract.states.errors import AttachConflictError, TemplateValidationError
from tai42_contract.states.models import StateTemplateDeclarations, StateTemplateReconcileInput
from tai42_contract.template import TemplateRenderError

from tai42_kit.states.templates.model import StateTemplate
from tai42_kit.states.templates.programs import DECLARATIONS_CHECK_VARIABLES, RECONCILE_JQ_VARIABLES, ProgramRender
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.data.json_schema_util import SCHEMA_REFS


def validate_attach_path(path: Any) -> None:
    """Refuse an attach ``path`` that is not a list of non-empty object keys (an attach never sits on a list index)."""
    if not isinstance(path, list):
        raise AttachConflictError("attach path must be a list of object keys")
    for seg in path:
        if not isinstance(seg, str) or not seg:
            raise AttachConflictError(
                f"attach path segment {seg!r} must be a non-empty object key (an attach never sits on a list index)"
            )


def effective_parameters(template: StateTemplate, parameters: dict[str, Any] | None) -> dict[str, Any]:
    """The parameter map an attach stores: ``template``'s defaults overlaid by the supplied ``parameters``."""
    return {**template.defaults(), **dict(parameters or {})}


async def validate_attach_values(
    template: StateTemplate,
    parameters: dict[str, Any] | None,
    declarations: dict[str, Any],
    render: ProgramRender,
) -> None:
    """Validate an attach's effective parameter values, then its declarations; loud on the first failure."""
    effective = effective_parameters(template, parameters)
    validate_effective_parameters(template, effective)
    await validate_attach_declarations(template, declarations, effective, render)


def validate_effective_parameters(template: StateTemplate, effective: dict[str, Any]) -> None:
    """Each effective parameter value against its parameter schema, and every no-default parameter supplied.

    Loud on the first failure.
    """
    for name, value in effective.items():
        param = template.parameters.get(name)
        if param is None:
            raise TemplateValidationError(f"attach supplies unknown parameter {name!r} for template {template.name!r}")
        try:
            Draft202012Validator(param.schema_, registry=SCHEMA_REFS).validate(value)
        except jsonschema.ValidationError as exc:
            raise TemplateValidationError(f"attach parameter {name!r} is invalid: {exc.message}") from exc
    for name, param in template.parameters.items():
        if not param.has_default and name not in effective:
            raise TemplateValidationError(
                f"attach of template {template.name!r} must supply parameter {name!r} (it has no default)"
            )


async def validate_attach_declarations(
    template: StateTemplate, declarations: dict[str, Any], effective: dict[str, Any], render: ProgramRender
) -> None:
    """The attach's declarations against the template's declarations schema and its optional ``check`` program.

    The ``check`` is rendered by ``render`` and binds ``effective`` as ``$parameters``; a render or
    program failure is the check's refusal, and its result must be ``true`` (a string result is the
    refusal's message). A compute-pool fault is not a refusal and propagates. Loud on the first
    failure.
    """
    if template.declarations is None:
        if declarations:
            raise TemplateValidationError(
                f"template {template.name!r} declares no declarations section, so none may be supplied"
            )
        return
    failed = f"template {template.name!r} declarations check failed to evaluate: "
    await _validate_against_section(
        declarations,
        template.declarations,
        variables=dict(zip(DECLARATIONS_CHECK_VARIABLES, (effective,), strict=True)),
        render=render,
        refusals=_SectionRefusals(
            invalid=f"attach declarations are invalid under template {template.name!r}: ",
            unrendered=failed,
            failed=failed,
            rejected=f"attach declarations rejected by template {template.name!r}: ",
            violated="the declarations violate the template's check rule",
        ),
    )


async def validate_reconcile_input(
    template: StateTemplate,
    value: Any,
    *,
    state: str,
    parameters: dict[str, Any],
    declarations: dict[str, Any],
    previous: dict[str, Any],
    render: ProgramRender,
) -> None:
    """The close input ``value`` of a declarations update against ``template``'s ``reconcile.input``.

    A template that declares no input admits only ``{}``. The ``check`` is rendered by ``render`` and
    binds :data:`~tai42_kit.states.templates.programs.RECONCILE_JQ_VARIABLES`; a render or program
    failure is the check's refusal, and its result must be ``true`` (a string result is the refusal's
    message). A compute-pool fault is not a refusal and propagates. Loud on the first failure.
    """
    updating = f"updating the declarations of template {template.name!r} on state {state!r}"
    if not isinstance(value, dict):
        raise TemplateValidationError(
            f"{updating}: options.close must be an object, the close input the template's reconcile declares; "
            f"got {type(value).__name__}"
        )
    declared = None if template.reconcile is None else template.reconcile.input
    if declared is None:
        if value:
            raise TemplateValidationError(
                f"{updating}: template {template.name!r} declares no reconcile input, so options.close carries "
                f"nothing; got keys {sorted(value)}"
            )
        return
    await _validate_against_section(
        value,
        declared,
        variables=dict(zip(RECONCILE_JQ_VARIABLES["input check"], (parameters, declarations, previous), strict=True)),
        render=render,
        refusals=_SectionRefusals(
            invalid=f"{updating}: the close input is invalid under the template's reconcile input schema: ",
            unrendered=f"template {template.name!r} reconcile input check ",
            failed=f"template {template.name!r} reconcile input check failed to evaluate: ",
            rejected="",
            violated=f"{updating}: the close input violates the template's reconcile input check",
        ),
    )


@dataclass(frozen=True, slots=True)
class _SectionRefusals:
    """The refusal texts of one template section: each the prefix of its cause, except ``violated``.

    ``violated`` is the cause ``rejected`` prefixes when the check gives no message of its own.
    """

    invalid: str
    unrendered: str
    failed: str
    rejected: str
    violated: str


async def _validate_against_section(
    value: dict[str, Any],
    section: StateTemplateDeclarations | StateTemplateReconcileInput,
    *,
    variables: dict[str, Any],
    render: ProgramRender,
    refusals: _SectionRefusals,
) -> None:
    """``value`` against ``section``'s schema, then its optional ``check``, whose result must be ``true``."""
    try:
        Draft202012Validator(section.schema_, registry=SCHEMA_REFS).validate(value)
    except jsonschema.ValidationError as exc:
        raise TemplateValidationError(f"{refusals.invalid}{exc.message}") from exc
    if section.check is None:
        return
    try:
        rendered = await render(section.check)
        result = await run_jq_first(rendered, value, variables=variables)
    except TemplateRenderError as exc:
        raise TemplateValidationError(f"{refusals.unrendered}{exc}") from exc
    except JqProgramError as exc:
        raise TemplateValidationError(f"{refusals.failed}{exc}") from exc
    if result is not True:
        cause = result if isinstance(result, str) else refusals.violated
        raise TemplateValidationError(f"{refusals.rejected}{cause}")


__all__ = [
    "effective_parameters",
    "validate_attach_declarations",
    "validate_attach_path",
    "validate_attach_values",
    "validate_effective_parameters",
    "validate_reconcile_input",
]
