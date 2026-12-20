"""The rules an attach's body holds: its path, and its parameter values and declarations against its template.

:func:`validate_attach_path` refuses a path that is not a list of non-empty object keys with
:class:`~tai42_contract.states.errors.AttachConflictError`. An attach supplies parameter values and
declarations for one template; its EFFECTIVE parameters
(:func:`effective_parameters`) are the template's defaults overlaid by the supplied values: the map
an attach stores and the runtime sees. :func:`validate_attach_values` checks each effective value
against its parameter's schema, every no-default parameter supplied, and the declarations against
the template's declarations schema and its optional ``check`` program, a validated template and its
stored document answering alike, loud with
:class:`~tai42_contract.states.errors.TemplateValidationError` on the first failure. The ``check``
is rendered through the renderer the caller gives (:data:`~tai42_kit.states.templates.programs.ProgramRender`)
and evaluated with the effective parameters bound as ``$parameters``. Needs the kit's ``jq`` extra
when a template carries a ``check``.
"""

from __future__ import annotations

import copy
from typing import Any

import jsonschema
from jsonschema import Draft202012Validator
from tai42_contract.states.errors import AttachConflictError, TemplateValidationError
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.template import TemplateRenderError

from tai42_kit.states.templates.model import StateTemplate
from tai42_kit.states.templates.programs import DECLARATIONS_CHECK_VARIABLES, ProgramRender
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.data.json_schema_util import SCHEMA_REFS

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
    """The parameter map an attach stores: ``template``'s defaults overlaid by the supplied ``parameters``."""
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
            Draft202012Validator(param.schema_, registry=SCHEMA_REFS).validate(value)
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
    try:
        Draft202012Validator(template.declarations.schema_, registry=SCHEMA_REFS).validate(declarations)
    except jsonschema.ValidationError as exc:
        raise TemplateValidationError(
            f"attach declarations are invalid under template {template.name!r}: {exc.message}"
        ) from exc


async def evaluate_declarations_check(
    template: AttachedTemplate, declarations: dict[str, Any], effective: dict[str, Any], render: ProgramRender
) -> None:
    """Run the template's optional ``check`` over ``declarations``, ``$parameters`` bound to ``effective``.

    The ``check`` is rendered by ``render``; a render or program failure is the check's refusal, and
    its result must be ``true`` (a string result is the refusal's message). A compute-pool fault is
    not a refusal and propagates.
    """
    if template.declarations is None or template.declarations.check is None:
        return
    variables = dict(zip(DECLARATIONS_CHECK_VARIABLES, (effective,), strict=True))
    try:
        rendered = await render(template.declarations.check)
        result = await run_jq_first(rendered, declarations, variables=variables)
    except (JqProgramError, TemplateRenderError) as exc:
        raise TemplateValidationError(
            f"template {template.name!r} declarations check failed to evaluate: {exc}"
        ) from exc
    if result is not True:
        message = result if isinstance(result, str) else "the declarations violate the template's check rule"
        raise TemplateValidationError(f"attach declarations rejected by template {template.name!r}: {message}")


__all__ = [
    "AttachedTemplate",
    "effective_parameters",
    "evaluate_declarations_check",
    "validate_attach_declarations",
    "validate_attach_declarations_schema",
    "validate_attach_path",
    "validate_attach_values",
    "validate_effective_parameters",
]
