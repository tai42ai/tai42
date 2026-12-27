"""The place of a key no declared type takes, read from pydantic's refusal of it and the value it refused."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from inspect import Parameter, Signature
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin, get_type_hints, is_typeddict

from pydantic import BaseModel, RootModel
from pydantic_core import ErrorDetails

UNDECLARED_KEY_REFUSALS = frozenset({"extra_forbidden", "unexpected_keyword_argument"})
"""The types of pydantic's refusal of a key nothing declares."""


def undeclared_key(annotation: Any, given: Any, error: ErrorDetails) -> str | None:
    """The dotted place in ``given`` of the key ``error`` refuses as one ``annotation`` does not declare.

    ``annotation`` is the type ``given`` was validated as, or the resolved signature of the function it was validated
    a call of. ``None`` for any other refusal, and for a key another form of a union takes: the value may be that
    form's, refused for another reason.
    """
    if error["type"] not in UNDECLARED_KEY_REFUSALS:
        return None
    place = _place(_forms(annotation), given, error["loc"])
    return None if place is None else ".".join(place)


def _place(forms: list[Any], value: Any, loc: tuple[int | str, ...]) -> list[str] | None:
    """The steps of ``loc`` that lie in ``value``, the last one a key none of ``forms`` declares.

    A step that is no key or index of the value names the form pydantic tried; one that is both is read as the key
    first.
    """
    step, *rest = loc
    held = holds_step(value, step)
    if not rest:
        return [str(step)] if held and not any(_inner(form, step) for form in forms) else None
    if held:
        inner = [found for form in forms for found in _inner(form, step)]
        place = _place(inner, value[step], tuple(rest))
        if place is not None:
            return [str(step), *place]
    return _place([form for form in forms if step in _tags(form)] or forms, value, tuple(rest))


def holds_step(value: Any, step: int | str) -> bool:
    """Whether ``step`` is a key or an index of ``value``."""
    if isinstance(value, Mapping):
        return step in value
    return isinstance(value, (list, tuple)) and isinstance(step, int) and 0 <= step < len(value)


def _forms(annotation: Any) -> list[Any]:
    """The forms a value of ``annotation`` may take: a union's members, a root model's root, else itself."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _forms(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return [form for member in get_args(annotation) for form in _forms(member)]
    if isinstance(annotation, type) and issubclass(annotation, RootModel):
        return _forms(annotation.model_fields["root"].annotation)
    return [annotation]


def _inner(form: Any, step: int | str) -> list[Any]:
    """The forms of what ``form`` declares at ``step``; none where it declares nothing there."""
    if isinstance(form, Signature):
        declared = _parameter(form, step)
    elif isinstance(form, type) and issubclass(form, BaseModel):
        declared = _field(form, step)
    elif is_typeddict(form):
        declared = get_type_hints(form, include_extras=True).get(str(step))
    else:
        declared = _item(form)
    return [] if declared is None else _forms(declared)


def _parameter(signature: Signature, name: int | str) -> Any:
    parameter = signature.parameters.get(str(name))
    if parameter is None:
        parameter = next((each for each in signature.parameters.values() if each.kind is Parameter.VAR_KEYWORD), None)
    return None if parameter is None else parameter.annotation


def _field(model: type[BaseModel], key: int | str) -> Any:
    for name, field in model.model_fields.items():
        if key in (name, field.alias, field.validation_alias):
            return field.annotation
    return None


def _item(form: Any) -> Any:
    """What a list, a set, a tuple or a mapping of ``form`` holds."""
    origin, args = get_origin(form) or form, get_args(form)
    if not (isinstance(origin, type) and issubclass(origin, (Mapping, Sequence, AbstractSet))) or origin is str:
        return None
    return args[-1] if args and args[-1] is not Ellipsis else args[0] if args else Any


def _tags(form: Any) -> list[Any]:
    """The literal values ``form``'s fields take, by which a tagged union names it."""
    if not (isinstance(form, type) and issubclass(form, BaseModel)):
        return []
    annotations = [field.annotation for field in form.model_fields.values()]
    return [tag for annotation in annotations if get_origin(annotation) is Literal for tag in get_args(annotation)]


__all__ = ["UNDECLARED_KEY_REFUSALS", "holds_step", "undeclared_key"]
