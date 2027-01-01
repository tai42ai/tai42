"""The root object of an adapted tool's input, read from the pydantic type that validates it.

A model root declares its fields and is open to undeclared keys when it allows extras; a
``dict[str, T]`` root declares no field and takes every key as a ``T``; a union of roots declares
the fields of them all, and which member a call is stays the union's to validate. The adapted callable
mirrors the root: one keyword parameter per declared field, and a trailing ``**extra`` exactly
when the root is open.
"""

from __future__ import annotations

from inspect import Parameter, get_annotations
from typing import Annotated, Any, NamedTuple, Union, get_args, get_origin, get_type_hints

from pydantic import MISSING, BaseModel, Field
from pydantic.fields import FieldInfo

from tai42_skeleton.exceptions.exceptions import TaiValidationError

_EXTRA = "extra"
_EXTRA_VALUES = "__pydantic_extra__"


class InputRoot(NamedTuple):
    """The declared fields of an input root and, when it is open, the type of every undeclared value."""

    fields: dict[str, FieldInfo]
    is_open: bool
    extra_type: Any


def input_root(root: Any, tool_name: str) -> InputRoot:
    """The shape of ``root``; a root that is not an object is refused, naming ``tool_name``."""
    if get_origin(root) is Annotated:
        root = get_args(root)[0]
    if isinstance(root, type) and issubclass(root, BaseModel):
        is_open = root.model_config.get("extra") == "allow"
        return InputRoot(dict(root.model_fields), is_open, _model_extra_type(root) if is_open else Any)
    if get_origin(root) is dict:
        return InputRoot({}, True, get_args(root)[1])
    if get_origin(root) is Union:
        return _union_root([input_root(member, tool_name) for member in get_args(root)], tool_name)
    raise TaiValidationError(f"Tool {tool_name!r} takes a {root!r} input; a tool's input must be an object")


def _union_root(members: list[InputRoot], tool_name: str) -> InputRoot:
    """The members' roots as one: a field is required where every member requires it, and open is what a member is.

    Two arguments that would take one parameter name are refused, naming ``tool_name``.
    """
    declared: dict[str, list[FieldInfo]] = {}
    for member in members:
        for name, field in member.fields.items():
            others = declared.setdefault(name, [])
            if others and others[0].alias != field.alias:
                raise TaiValidationError(
                    f"Tool {tool_name!r} takes one of several inputs, two of which have different arguments "
                    f"for the one parameter name {name!r}"
                )
            others.append(field)
    fields = {
        name: _either(same, required=len(same) == len(members) and all(field.is_required() for field in same))
        for name, same in declared.items()
    }
    extra_types = tuple(member.extra_type for member in members if member.is_open)
    return InputRoot(fields, bool(extra_types), _union_of(extra_types) if extra_types else Any)


def _either(fields: list[FieldInfo], *, required: bool) -> FieldInfo:
    """One field taking what any of ``fields``, the members' declarations of one argument, takes."""
    types = tuple(Annotated[field.annotation, *field.metadata, advertised(field)] for field in fields)
    return FieldInfo(annotation=_union_of(types), default=... if required else MISSING, alias=fields[0].alias)


def _union_of(types: tuple[Any, ...]) -> Any:
    return Union[types]  # noqa: UP007 - typing caches a union by its members alone, so a fold with ``|`` can change their order


def advertised(field: FieldInfo) -> FieldInfo:
    """What the server said of an argument beside its type: its title, description, format, secret mark and default.

    Only what it said is set, since what is set here replaces what the argument's type carries.
    """
    extra = dict(field.json_schema_extra) if isinstance(field.json_schema_extra, dict) else {}
    if not field.is_required() and field.default is not MISSING:
        extra["default"] = field.default
    said = {"title": field.title, "description": field.description, "json_schema_extra": extra or None}
    return Field(**{name: value for name, value in said.items() if value is not None})


def _model_extra_type(model: type[BaseModel]) -> Any:
    """The type ``model`` declares for its undeclared values.

    Read alone: a field may name a type only pydantic's own namespace resolves.
    """
    owner = next(base for base in model.__mro__ if _EXTRA_VALUES in get_annotations(base) or base is BaseModel)
    if owner is BaseModel:
        return Any
    # A class, so that its hints are read as ``owner``'s: a generated model names a module nobody imports.
    declared = type(
        owner.__name__,
        (),
        {"__module__": owner.__module__, "__annotations__": {_EXTRA_VALUES: get_annotations(owner)[_EXTRA_VALUES]}},
    )
    extra = get_type_hints(declared, localns=dict(vars(owner)), include_extras=True)[_EXTRA_VALUES]
    if get_origin(extra) is dict:
        return get_args(extra)[1]
    return Any


def extra_parameter(declared: set[str], annotation: Any) -> Parameter:
    """The ``**extra`` parameter of an open root, named apart from every declared parameter."""
    name = _EXTRA
    while name in declared:
        name += "_"
    return Parameter(name, Parameter.VAR_KEYWORD, annotation=annotation)
