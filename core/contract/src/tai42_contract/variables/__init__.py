"""The variable: one named value a member owns, a plain text or a secret."""

from __future__ import annotations

from tai42_contract.variables.models import (
    VARIABLE_KIND,
    VARIABLE_NAME_PATTERN,
    Variable,
    VariableFields,
    VariableView,
    lawful_variable_name,
)

__all__ = [
    "VARIABLE_KIND",
    "VARIABLE_NAME_PATTERN",
    "Variable",
    "VariableFields",
    "VariableView",
    "lawful_variable_name",
]
