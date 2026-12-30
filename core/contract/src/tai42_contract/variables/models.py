"""The variable as an owned kind: its kind, the law of its name, its record and its view."""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar, Final, Literal, Self

from pydantic import BaseModel, field_validator, model_validator

from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel

#: The variable kind, a team thing named by its ``name``.
VARIABLE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="variables", feature="variables", noun=KindNoun(one="variable", many="variables")
)

#: The law of a variable's name, which code reads it by.
VARIABLE_NAME_PATTERN: Final = "^[A-Z][A-Z0-9_]{0,63}$"


def lawful_variable_name(name: str) -> str:
    """``name``, or :class:`ValueError` with the law's text where it does not follow :data:`VARIABLE_NAME_PATTERN`."""
    if re.fullmatch(VARIABLE_NAME_PATTERN, name) is None:
        raise ValueError(f"variable name {name} must match {VARIABLE_NAME_PATTERN}")
    return name


class VariableFields(BaseModel):
    """A variable's name and value.

    ``value`` is a plain variable's text as typed, and ``None`` on every secret one, whose text no
    record and no view carries.
    """

    name: str
    value: str | None
    secret: bool
    created_at: datetime
    updated_at: datetime

    @field_validator("name")
    @classmethod
    def _require_lawful_name(cls, name: str) -> str:
        return lawful_variable_name(name)

    @model_validator(mode="after")
    def _require_a_value_where_plain(self) -> Self:
        if self.secret != (self.value is None):
            raise ValueError("value is null exactly where the variable is secret")
        return self


class Variable(VariableFields, OwnedRecord):
    """One variable's record; a variable is not renamed and never fires by itself."""

    ownership_kind: ClassVar[OwnedKind] = VARIABLE_KIND


class VariableView(VariableFields):
    """A variable as its doors answer it: its fields, whether it holds a value, and whose it is.

    ``has_value`` is ``False`` on a secret whose value was emptied, and on nothing else.
    """

    has_value: bool
    owner: str
    owner_display_name: str
    visibility: Literal["private", "shared"]
    shared_with: list[str] | Literal["*"] | None
    enabled: bool
    transferred_by: str | None
    transferred_at: datetime | None


__all__ = [
    "VARIABLE_KIND",
    "VARIABLE_NAME_PATTERN",
    "Variable",
    "VariableFields",
    "VariableView",
    "lawful_variable_name",
]
