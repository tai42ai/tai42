"""A call's arguments read from what a face was handed, each refusal of their shape worded once for every face.

An unknown key is refused as ``unknown field <place>``, its place the path to it; any other refusal names each field
and its rule.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import UnionType
from typing import Annotated, Any, Union, get_args, get_origin

from pydantic import BaseModel, RootModel, ValidationError
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.input import ModelCallArguments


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


def _unknown_key(annotation: Any, value: Any) -> str | None:
    """The place in ``value`` of the first key no form of ``annotation`` declares; ``None`` where there is none.

    The keys of a mapping the caller shapes are its own.
    """
    forms = _forms(annotation)
    if isinstance(value, list):
        items = [get_args(form)[0] for form in forms if get_origin(form) is list]
        inner = [(str(index), items, item) for index, item in enumerate(value)]
    elif isinstance(value, dict) and not any(get_origin(form) is dict for form in forms):
        models = [form.model_fields for form in forms if isinstance(form, type) and issubclass(form, BaseModel)]
        if not models:
            return None
        inner = [(key, [fields[key].annotation for fields in models if key in fields], v) for key, v in value.items()]
        for key, declared, _ in inner:
            if not declared:
                return key
    else:
        return None
    for step, declared, held in inner:
        for form in declared:
            place = _unknown_key(form, held)
            if place is not None:
                return f"{step}.{place}"
    return None


def read_arguments[M: ModelCallArguments](model: type[M], given: Mapping[str, Any]) -> M:
    """``given`` read as ``model``; a shape it does not take is refused."""
    try:
        return model.model_validate(given)
    except ValidationError as exc:
        unknown = _unknown_key(model, given)
        if unknown is not None:
            raise BadRequestError(f"unknown field {unknown}") from exc
        raise BadRequestError(f"invalid model call: {refusals_text(model, exc)}") from exc


__all__ = ["read_arguments"]
