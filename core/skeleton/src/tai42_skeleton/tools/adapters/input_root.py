"""The root object of an adapted tool's input, read from the pydantic type that validates it.

A model root declares its fields and is open to undeclared keys when it allows extras; a
``dict[str, T]`` root declares no field and takes every key as a ``T``. The adapted callable
mirrors the root: one keyword parameter per declared field, and a trailing ``**extra`` exactly
when the root is open.
"""

from __future__ import annotations

from inspect import Parameter
from typing import Any, NamedTuple, get_args, get_origin, get_type_hints

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from tai42_skeleton.exceptions.exceptions import TaiValidationError

_EXTRA = "extra"


class InputRoot(NamedTuple):
    """The declared fields of an input root and, when it is open, the type of every undeclared value."""

    fields: dict[str, FieldInfo]
    is_open: bool
    extra_type: Any


def input_root(root: Any, tool_name: str) -> InputRoot:
    """The shape of ``root``; a root that is not an object is refused, naming ``tool_name``."""
    if isinstance(root, type) and issubclass(root, BaseModel):
        is_open = root.model_config.get("extra") == "allow"
        return InputRoot(dict(root.model_fields), is_open, _model_extra_type(root) if is_open else Any)
    if get_origin(root) is dict:
        return InputRoot({}, True, get_args(root)[1])
    raise TaiValidationError(f"Tool {tool_name!r} takes a {root!r} input; a tool's input must be an object")


def _model_extra_type(model: type[BaseModel]) -> Any:
    extra = get_type_hints(model).get("__pydantic_extra__")
    if get_origin(extra) is dict:
        return get_args(extra)[1]
    return Any


def extra_parameter(declared: set[str], annotation: Any) -> Parameter:
    """The ``**extra`` parameter of an open root, named apart from every declared parameter."""
    name = _EXTRA
    while name in declared:
        name += "_"
    return Parameter(name, Parameter.VAR_KEYWORD, annotation=annotation)
