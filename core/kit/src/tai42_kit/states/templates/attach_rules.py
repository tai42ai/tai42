"""The rules an attach's body holds: its path, and its parameter values, declarations and close input.

:func:`validate_attach_path` refuses a path that is not a list of non-empty object keys with
:class:`~tai42_contract.states.errors.AttachConflictError`. An attach supplies parameter values and
declarations for one template; its EFFECTIVE parameters (:func:`effective_parameters`) are the
template's defaults overlaid by the supplied values: the map a program, a check and a render read,
filled at each read; an attachment holds the supplied values alone. :func:`validate_attach_values`
checks each effective value against its parameter's schema, every no-default parameter supplied, and
the declarations against the template's declarations schema and its optional ``check`` program, a
validated template and its stored document answering alike, loud with
:class:`~tai42_contract.states.errors.TemplateValidationError` on the first failure. The ``check``
is rendered through the renderer the caller gives
(:data:`~tai42_kit.states.templates.programs.ProgramRender`) and evaluated, in the view of the jq
library its caller binds, with the effective parameters bound as ``$parameters``.
:func:`validate_reconcile_input` checks the close input of a declarations update against the
template's ``reconcile.input``, its schema and its optional ``check``. Needs the kit's ``jq`` extra
when a template carries a ``check``.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

import jsonschema
from tai42_contract.states.errors import AttachConflictError, TemplateValidationError
from tai42_contract.states.models import (
    StateTemplateDeclarations,
    StateTemplateDocument,
    StateTemplateReconcileInput,
)
from tai42_contract.template import TemplateRenderError

from tai42_kit.states.templates.model import StateTemplate
from tai42_kit.states.templates.programs import DECLARATIONS_CHECK_VARIABLES, RECONCILE_JQ_VARIABLES, ProgramRender
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.data.json_schema_util import schema_validator

#: A template whose parameters and declarations an attach reads: validated, or its stored document.
type AttachedTemplate = StateTemplate | StateTemplateDocument


def validate_attach_path(path: Any) -> None:
    """Refuse an attach ``path`` that is not a list of non-empty object keys (an attach never sits on a list index)."""
    if not isinstance(path, list):
        raise AttachConflictError("attach path must be a list of object keys")
    for seg in path:
        if not isinstance(seg, str) or not seg:
            raise AttachConflictError(
                f"attach path segment {seg!r} must be a non-empty object key (an attach never sits on a list index)"
            )


def effective_parameters(template: AttachedTemplate, parameters: dict[str, Any] | None) -> dict[str, Any]:
    """``template``'s defaults as they stand, overlaid by ``parameters``, the values an attach supplied."""
    defaults = {name: copy.deepcopy(p.default) for name, p in template.parameters.items() if p.has_default}
    return {**defaults, **dict(parameters or {})}


async def validate_attach_values(
    template: AttachedTemplate,
    parameters: dict[str, Any] | None,
    declarations: dict[str, Any],
    render: ProgramRender,
) -> None:
    """Validate an attach's effective parameter values, then its declarations; loud on the first failure."""
    effective = effective_parameters(template, parameters)
    validate_effective_parameters(template, effective)
    await validate_attach_declarations(template, declarations, effective, render)


def validate_effective_parameters(template: AttachedTemplate, effective: dict[str, Any]) -> None:
    """Each effective parameter value against its parameter schema, and every no-default parameter supplied.

    Loud on the first failure.
    """
    for name, value in effective.items():
        param = template.parameters.get(name)
        if param is None:
            raise TemplateValidationError(f"attach supplies unknown parameter {name!r} for template {template.name!r}")
        try:
            schema_validator(param.schema_).validate(value)
        except jsonschema.ValidationError as exc:
            raise TemplateValidationError(f"attach parameter {name!r} is invalid: {exc.message}") from exc
    for name, param in template.parameters.items():
        if not param.has_default and name not in effective:
            raise TemplateValidationError(
                f"attach of template {template.name!r} must supply parameter {name!r} (it has no default)"
            )


async def validate_attach_declarations(
    template: AttachedTemplate, declarations: dict[str, Any], effective: dict[str, Any], render: ProgramRender
) -> None:
    """The attach's declarations against the template's declarations schema, then its optional ``check`` program."""
    validate_attach_declarations_schema(template, declarations)
    await evaluate_declarations_check(template, declarations, effective, render)


def validate_attach_declarations_schema(template: AttachedTemplate, declarations: dict[str, Any]) -> None:
    """The attach's declarations against the template's declarations schema; none where it declares none."""
    if template.declarations is None:
        if declarations:
            raise TemplateValidationError(
                f"template {template.name!r} declares no declarations section, so none may be supplied"
            )
        return
    _validate_section_schema(
        declarations,
        template.declarations,
        invalid=f"attach declarations are invalid under template {template.name!r}: ",
    )


async def evaluate_declarations_check(
    template: AttachedTemplate, declarations: dict[str, Any], effective: dict[str, Any], render: ProgramRender
) -> None:
    """Run the template's optional ``check`` over ``declarations``, ``$parameters`` bound to ``effective``.

    The ``check`` is rendered by ``render``; a render or program failure is the check's refusal, and
    its result must be ``true`` (a string result is the refusal's message). A compute-pool fault is
    not a refusal and propagates.
    """
    if template.declarations is None:
        return
    failed = f"template {template.name!r} declarations check failed to evaluate: "
    await _evaluate_section_check(
        declarations,
        template.declarations,
        variables=dict(zip(DECLARATIONS_CHECK_VARIABLES, (effective,), strict=True)),
        render=render,
        refusals=_CheckRefusals(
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
    _validate_section_schema(
        value,
        declared,
        invalid=f"{updating}: the close input is invalid under the template's reconcile input schema: ",
    )
    await _evaluate_section_check(
        value,
        declared,
        variables=dict(zip(RECONCILE_JQ_VARIABLES["input check"], (parameters, declarations, previous), strict=True)),
        render=render,
        refusals=_CheckRefusals(
            unrendered=f"template {template.name!r} reconcile input check ",
            failed=f"template {template.name!r} reconcile input check failed to evaluate: ",
            rejected="",
            violated=f"{updating}: the close input violates the template's reconcile input check",
        ),
    )


def _validate_section_schema(
    value: dict[str, Any], section: StateTemplateDeclarations | StateTemplateReconcileInput, *, invalid: str
) -> None:
    """``value`` against ``section``'s schema; ``invalid`` prefixes the refusal's cause."""
    try:
        schema_validator(section.schema_).validate(value)
    except jsonschema.ValidationError as exc:
        raise TemplateValidationError(f"{invalid}{exc.message}") from exc


@dataclass(frozen=True, slots=True)
class _CheckRefusals:
    """The refusal texts of one template section's check: each the prefix of its cause, except ``violated``.

    ``violated`` is the cause ``rejected`` prefixes when the check gives no message of its own.
    """

    unrendered: str
    failed: str
    rejected: str
    violated: str


async def _evaluate_section_check(
    value: dict[str, Any],
    section: StateTemplateDeclarations | StateTemplateReconcileInput,
    *,
    variables: dict[str, Any],
    render: ProgramRender,
    refusals: _CheckRefusals,
) -> None:
    """``value`` against ``section``'s optional ``check``, whose result must be ``true``."""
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
    "AttachedTemplate",
    "effective_parameters",
    "evaluate_declarations_check",
    "validate_attach_declarations",
    "validate_attach_declarations_schema",
    "validate_attach_path",
    "validate_attach_values",
    "validate_effective_parameters",
    "validate_reconcile_input",
]
