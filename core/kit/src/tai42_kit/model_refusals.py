"""Renders a pydantic refusal value-free: the declared field path beside the rule; the structured path-and-type list."""

from __future__ import annotations

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from inspect import Parameter, Signature
from types import UnionType
from typing import Annotated, Any, TypeGuard, Union, get_args, get_origin

from pydantic import BaseModel, RootModel, Tag, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import ErrorDetails

from tai42_kit.undeclared_keys import undeclared_key


def validation_error_fields(exc: ValidationError) -> list[dict[str, Any]]:
    """Field paths + error types from a pydantic ``ValidationError``, values stripped.

    A pydantic v2 error entry carries the offending ``input`` (and a ``ctx`` that can
    hold values), and ``str(exc)`` renders them inline — a secret in a rejected field
    (e.g. a connector ``config_values`` value) would otherwise ride the 400/422 body.
    This yields only the dotted field ``loc`` and the error ``type`` per entry, so a
    client learns WHICH field failed and HOW, never WHAT was sent.
    """
    return [{"loc": list(error["loc"]), "type": error["type"]} for error in exc.errors(include_url=False)]


def unknown_field_text(place: str) -> str:
    """The refusal of a key nothing declares, ``place`` the path to it."""
    return f"unknown field {place}"


@dataclass(frozen=True)
class Refusals:
    """What a refused value is refused for: its refusals' text, and whether keys nothing declares are all of them."""

    text: str
    unknown_fields_alone: bool


def read_refusals(annotation: Any, exc: ValidationError, given: Any) -> Refusals:
    """Each refusal ``exc`` makes of ``given``, as :func:`refusals_text` words them with the refused value."""
    errors = exc.errors()
    unknown_keys = [undeclared_key(annotation, given, error) for error in errors]
    holders = {key.rpartition(".")[0] for key in unknown_keys if key is not None} - {""}
    refusals: dict[str, None] = {}
    unknown_fields_alone = True
    for error, unknown in zip(errors, unknown_keys, strict=True):
        if unknown is not None:
            refusals[unknown_field_text(unknown)] = None
        elif (path := _declared_path(annotation, error["loc"])) not in holders:
            unknown_fields_alone = False
            refusals[_refusal(path, error)] = None
    return Refusals(text="; ".join(refusals), unknown_fields_alone=unknown_fields_alone)


def refusals_text(annotation: Any, exc: ValidationError, *, given: Any = None) -> str:
    """Each refusal of ``exc`` as ``<declared field path>: <rule>``, joined by ``"; "``.

    ``annotation`` is the type the refused value was validated as: a model, any annotation a
    ``TypeAdapter`` validates, or the resolved signature of the function it validated a call of.

    The path steps through a list item's index and through the tag of a discriminated union's chosen
    variant, and stops at content the caller chose: a mapping key or a key that names no declared
    field. The path carries no input value, and a union's unknown tag is rendered from the error's
    context. The rule is the error's own text, shown as written: a validator's ``ValueError`` text after
    pydantic's ``Value error, ``, and pydantic's text, which for some types quotes part of the input (a
    UUID's first invalid character).

    With ``given``, the refused value, a key nothing declares is named with its place, as
    ``unknown field <place>``, a refusal every form of a union makes alike is told once, and a value
    holding such a key is refused for the key alone, not for the forms it does not have.
    """
    if given is None:
        return "; ".join(_refusal(_declared_path(annotation, error["loc"]), error) for error in exc.errors())
    return read_refusals(annotation, exc, given).text


def _refusal(path: str, error: ErrorDetails) -> str:
    """``<path>: <rule>``, or the rule alone when the path names no declared field."""
    return f"{path}: {_rule_text(error)}" if path else _rule_text(error)


def _declared_path(annotation: Any, loc: tuple[int | str, ...]) -> str:
    """The dotted path of ``loc`` through declared fields, empty where it names none."""
    path: list[str] = []
    discriminator: Any = None
    for part in loc:
        if isinstance(annotation, Signature):
            step = _parameter_step(annotation, part)
        else:
            step = _path_step(annotation, discriminator, part)
        if step is None:
            break
        shown, annotation, discriminator = step
        if shown:
            path.append(str(part))
    return ".".join(path)


def _parameter_step(signature: Signature, part: int | str) -> tuple[bool, Any, Any] | None:
    """:func:`_path_step` read against ``signature``: the parameter ``part`` names, ``None`` where it names none."""
    parameter = signature.parameters.get(part) if isinstance(part, str) else None
    if parameter is None or parameter.kind is Parameter.VAR_KEYWORD:
        return None
    return True, parameter.annotation, None


def _path_step(annotation: Any, discriminator: Any, part: int | str) -> tuple[bool, Any, Any] | None:
    """One location ``part`` read against ``annotation``: whether it is shown, and where it leads.

    The step leads to the next annotation and the discriminator it carries; ``None`` where the path
    stops: a key the caller chose, an unknown tag, or a plain union's member.
    """
    if _is_model(annotation):
        field = annotation.model_fields.get(part) if isinstance(part, str) else None
        if field is not None:
            return True, field.annotation, field.discriminator
        if issubclass(annotation, RootModel):
            root = annotation.model_fields["root"]
            return _path_step(root.annotation, root.discriminator, part)
        return None
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        inner, *metadata = args
        declared = (meta.discriminator for meta in metadata if isinstance(meta, FieldInfo) and meta.discriminator)
        return _path_step(inner, next(declared, discriminator), part)
    if origin is Union or origin is UnionType:
        members = [member for member in args if member is not type(None)]
        if len(members) == 1:
            return _path_step(members[0], discriminator, part)
        variant = _tagged_variant(members, discriminator, part)
        return None if variant is None else (False, variant, None)
    if isinstance(part, int) and origin in (list, set, frozenset, Sequence, AbstractSet):
        return True, args[0] if args else Any, None
    if isinstance(part, int) and origin is tuple and args:
        variadic = len(args) == 2 and args[1] is Ellipsis
        if variadic or part < len(args):
            return True, args[0] if variadic else args[part], None
    return None


def _tagged_variant(members: list[Any], discriminator: Any, tag: int | str) -> Any:
    """The member of a discriminated union whose tag is ``tag``, else ``None``.

    A callable discriminator's member carries the tag in its ``Tag``; a field discriminator's member
    carries it in that field's literal.
    """
    for member in members:
        target, *metadata = get_args(member) if get_origin(member) is Annotated else (member,)
        tags = [meta.tag for meta in metadata if isinstance(meta, Tag)]
        if tags:
            if tag in tags:
                return target
            continue
        if isinstance(discriminator, str) and _is_model(target):
            tag_field = target.model_fields.get(discriminator)
            if tag_field is not None and tag in get_args(tag_field.annotation):
                return target
    return None


def _is_model(annotation: Any) -> TypeGuard[type[BaseModel]]:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _rule_text(error: ErrorDetails) -> str:
    """The violated rule of one pydantic error, without the input.

    A discriminated union's unknown-tag message quotes the sent tag, so it is rendered from the
    error's context: the discriminator and the expected tags.
    """
    if error["type"] == "union_tag_invalid":
        ctx = error.get("ctx") or {}
        return f"{ctx['discriminator']} must be one of the expected tags: {ctx['expected_tags']}"
    return error["msg"]


__all__ = ["Refusals", "read_refusals", "refusals_text", "unknown_field_text", "validation_error_fields"]
