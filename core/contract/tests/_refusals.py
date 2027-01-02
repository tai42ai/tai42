"""Checks of what a frozen value or an abstract class refuses at runtime."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields
from typing import TYPE_CHECKING

import pytest
from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:
    from _typeshed import DataclassInstance


def assert_frozen(instance: BaseModel | DataclassInstance) -> None:
    """Every field of ``instance`` refuses an assignment."""
    if isinstance(instance, BaseModel):
        names, refusal = list(type(instance).model_fields), ValidationError
    else:
        names, refusal = [field.name for field in fields(instance)], FrozenInstanceError
    assert names
    for name in names:
        with pytest.raises(refusal):
            setattr(instance, name, getattr(instance, name))


def assert_cannot_be_built(cls: type, naming: str = "abstract") -> None:
    """Building ``cls`` is refused for the members it leaves open, the refusal matching ``naming``."""
    with pytest.raises(TypeError, match=naming):
        cls()
