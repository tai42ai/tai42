"""The platform state-template document: its model, its validation, and the compile of its programs.

A state TEMPLATE is ONE JSON document an operator attaches to a state: a schema fragment
with fillable parameters, per-path writer regimes, attach-time declarations, program bodies, and a
trace switch. This package owns the document SHAPE, the rules a document holds, and the pure
transforms over it; the states service and any stand-in for it run the same code. The document
holds only what the platform owns; a consumer keeps its own documents beside the template under
its own kind (validated through its registered attach validator), and any key outside the platform
set is refused.

- :func:`~tai42_kit.states.templates.validate.validate_template` parses and checks a raw
  document against every platform rule, raising on the first violation: pydantic's
  ``ValidationError`` where the document does not parse as a
  :class:`~tai42_contract.states.models.StateTemplateDocument`,
  :class:`~tai42_contract.states.errors.TemplateValidationError` on every other rule.
- :func:`~tai42_kit.states.templates.programs.compile_programs` renders and compiles every
  program body of a validated template (needs the kit's ``jq`` extra).
- :func:`~tai42_kit.states.templates.parameters.substitute_parameters` replaces
  ``{"$parameter": "<name>"}`` markers in a fragment with supplied values.
- :func:`~tai42_kit.states.templates.regimes.regime_for` names the writer regime governing a
  record path.
- :func:`~tai42_kit.states.templates.attach_rules.validate_attach_path` checks an attach's path
  and :func:`~tai42_kit.states.templates.attach_rules.validate_attach_values` its parameter
  values and declarations against the template,
  :func:`~tai42_kit.states.templates.attach_rules.validate_reconcile_input` the close input of a
  declarations update against the template's ``reconcile.input``;
  :func:`~tai42_kit.states.templates.attach_rules.effective_parameters` fills the template's
  defaults into the parameter values an attach supplied, at each read of them.
- :func:`~tai42_kit.states.templates.compose.compose_effective_schema` places each attachment's
  substituted (and, when the template traces, ``_trace``-stamped by
  :func:`~tai42_kit.states.templates.trace.inject_trace`) fragment into a base schema: the state's
  effective schema.
"""

from __future__ import annotations

from tai42_kit.states.templates.attach_rules import (
    effective_parameters,
    validate_attach_path,
    validate_attach_values,
    validate_reconcile_input,
)
from tai42_kit.states.templates.compose import compose_effective_schema
from tai42_kit.states.templates.model import TEMPLATE_KIND, StateTemplate
from tai42_kit.states.templates.parameters import substitute_parameters
from tai42_kit.states.templates.programs import (
    DECLARATIONS_CHECK_VARIABLES,
    RECONCILE_CONTEXT_VARIABLES,
    RECONCILE_JQ_VARIABLES,
    compile_programs,
)
from tai42_kit.states.templates.regimes import REGIMES, regime_for
from tai42_kit.states.templates.validate import (
    validate_template,
    validate_template_document,
    validate_template_fragment,
)

__all__ = [
    "DECLARATIONS_CHECK_VARIABLES",
    "RECONCILE_CONTEXT_VARIABLES",
    "RECONCILE_JQ_VARIABLES",
    "REGIMES",
    "TEMPLATE_KIND",
    "StateTemplate",
    "compile_programs",
    "compose_effective_schema",
    "effective_parameters",
    "regime_for",
    "substitute_parameters",
    "validate_attach_path",
    "validate_attach_values",
    "validate_reconcile_input",
    "validate_template",
    "validate_template_document",
    "validate_template_fragment",
]
