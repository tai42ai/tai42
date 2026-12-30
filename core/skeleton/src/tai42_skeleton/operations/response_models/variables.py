"""Response models for the variables' operations."""

from __future__ import annotations

from pydantic import BaseModel
from tai42_contract.variables import VariableView


class VariableListView(BaseModel):
    """The variables in the caller's reach, in name order."""

    items: list[VariableView]


class VariableDeleted(BaseModel):
    """The confirmation of a variable's delete."""

    name: str
