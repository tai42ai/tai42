"""Renders a pydantic refusal value-free: the declared field path beside the rule; the structured path-and-type list."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from inspect import Parameter, Signature
from types import UnionType
from typing import Annotated, Any, TypeGuard, Union, get_args, get_origin

from pydantic import BaseModel, RootModel, Tag, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import ErrorDetails

from tai42_kit.undeclared_keys import UNDECLARED_KEY_REFUSALS, holds_step, undeclared_key

_KEY_REFUSALS = UNDECLARED_KEY_REFUSALS | {"missing"}

type _Told = tuple[tuple[int | str, ...], str, str]
"""One refusal by its place, its type and its rule's words."""


def validation_error_fields(exc: ValidationError) -> list[dict[str, Any]]:
    """Field paths + error types from a pydantic ``ValidationError``, values stripped.

    A pydantic v2 error entry carries the offending ``input`` (and a ``ctx`` that can
    hold values), and ``str(exc)`` renders them inline — a secret in a rejected field
    (e.g. a connector ``config_values`` value) would otherwise ride the 400/422 body.
    This yields only the dotted field ``loc`` and the error ``type`` per entry, so a
    client learns WHICH field failed and HOW, never WHAT was sent.
    """
    return [{"loc": list(error["loc"]), "type": error["type"]} for error in exc.errors(include_url=False)]


def refused_fields_text(exc: ValidationError) -> str:
    """Each refusal of ``exc`` as ``<field path>: <error type>``, joined by ``"; "``: no value and no rule's words.

    A refusal of the whole model has no path and is told by its type alone.
    """
    return "; ".join(
        ": ".join(filter(None, (".".join(map(str, field["loc"])), field["type"])))
        for field in validation_error_fields(exc)
    )


def unknown_field_text(place: str) -> str:
    """The refusal of a key nothing declares, ``place`` the path to it."""
    return f"unknown field {place}"


@dataclass(frozen=True)
class Refusals:
    """What a refused value is refused for: its refusals' text, and whether keys nothing declares are all of them."""

    text: str
    unknown_fields_alone: bool


def read_refusals(annotation: Any, exc: ValidationError, given: Any, markers: bool = False) -> Refusals:
    """Each refusal ``exc`` makes of ``given``, as :func:`refusals_text` words them with the refused value."""
    errors = exc.errors()
    unknown_keys = [undeclared_key(annotation, given, error) for error in errors]
    holders = {key.rpartition(".")[0] for key in unknown_keys if key is not None} - {""}
    alike = _refused_as_written(annotation, given, {error["loc"] for error in errors}) if markers else None
    refusals: dict[str, None] = {}
    unknown_fields_alone = True
    for error, unknown in zip(errors, unknown_keys, strict=True):
        if unknown is not None:
            refusals[unknown_field_text(unknown)] = None
        elif (path := _declared_path(annotation, error["loc"], given)) not in holders:
            unknown_fields_alone = False
            refusals[_refusal(path, error, alike)] = None
    return Refusals(text="; ".join(refusals), unknown_fields_alone=unknown_fields_alone)


def refusals_text(annotation: Any, exc: ValidationError, *, given: Any = None, markers: bool = False) -> str:
    """Each refusal of ``exc`` as ``<declared field path>: <rule>``, joined by ``"; "``.

    ``annotation`` is the type the refused value was validated as: a model, any annotation a
    ``TypeAdapter`` validates, or the resolved signature of the function it validated a call of.

    The path steps through a list item's index and through the tag of a discriminated union's chosen
    variant, and stops at content the caller chose: a mapping key, without ``given``, or a key that names
    no declared field. The path carries no input value, and a union's unknown tag is rendered from the
    error's context. The rule is the error's own text, shown as written: a validator's ``ValueError`` text after
    pydantic's ``Value error, ``, and pydantic's text, which for some types quotes part of the input (a
    UUID's first invalid character).

    With ``given``, the refused value, a key nothing declares is named with its place, as
    ``unknown field <place>``, a refusal every form of a union makes alike is told once, and a value
    holding such a key is refused for the key alone, not for the forms it does not have. The path then
    steps through a mapping's key that ``given`` holds. ``given`` may be the document as written, its
    ``!ENV`` markers kept: a key a marker gave does not stand in it, so the path stops at the mapping
    around it, or names the declared field it spells.

    ``markers`` says that ``given`` is that written document and ``exc`` refused its resolved reading: a rule's
    words are told only where the written document, validated itself without each marker of a mapping whose text
    alone its field refuses, gives the same refusal at the same place. A key that is missing or not declared is
    always told.
    """
    if given is None:
        return "; ".join(_refusal(_declared_path(annotation, error["loc"]), error) for error in exc.errors())
    return read_refusals(annotation, exc, given, markers).text


def _refused_as_written(annotation: Any, written: Any, refused: AbstractSet[tuple[int | str, ...]]) -> frozenset[_Told]:
    """The refusals of ``written`` validated itself, ``refused`` the places its resolved reading is refused at.

    A marker refused at any other place breaks its field by its text alone, and a block's own rules run only once
    its fields are valid: it is left out, its field's default standing, and the document is validated again.
    """
    adapter = TypeAdapter(annotation)
    document = _plain_copy(written)
    while True:
        try:
            adapter.validate_python(document)
        except ValidationError as exc:
            errors = exc.errors()
        else:
            return frozenset()
        leaves = [_marker_leaf(document, error["loc"]) for error in errors if error["loc"] not in refused]
        markers = [leaf for leaf in leaves if leaf is not None]
        if not markers:
            return frozenset(_told(error) for error in errors)
        for holder, key in markers:
            holder.pop(key, None)


def _plain_copy(value: Any) -> Any:
    """``value`` as plain dicts and lists.

    A round-trip document reads a key dropped from it again from its merge source.
    """
    if isinstance(value, Mapping):
        return {key: _plain_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_copy(item) for item in value]
    return value


def _marker_leaf(document: Any, loc: tuple[int | str, ...]) -> tuple[dict[Any, Any], int | str] | None:
    """The mapping and the key of the value at ``loc`` where it is a marker, else ``None``.

    A part of ``loc`` that ``document`` does not hold names the form of a union pydantic tried.
    """
    # Imported here: every import of the settings reads this module, and would load the whole data package.
    from tai42_kit.utils.data.env_markers import is_env_marker

    holder: Any = None
    key: int | str = ""
    value = document
    for part in loc:
        if holds_step(value, part):
            holder, key, value = value, part, value[part]
    return (holder, key) if isinstance(holder, dict) and is_env_marker(value) else None


def _told(error: ErrorDetails) -> _Told:
    return error["loc"], error["type"], _rule_text(error)


def _refusal(path: str, error: ErrorDetails, alike: AbstractSet[_Told] | None = None) -> str:
    """``<path>: <rule>``, or the rule alone when the path names no declared field.

    With ``alike``, the refusals whose words may be told, any other rule is its type alone; a key that is missing
    or not declared is refused without its value and always told.
    """
    told = alike is None or error["type"] in _KEY_REFUSALS or _told(error) in alike
    rule = _rule_text(error) if told else f"the value is refused ({error['type']})"
    return f"{path}: {rule}" if path else rule


def _declared_path(annotation: Any, loc: tuple[int | str, ...], given: Any = None) -> str:
    """The dotted path of ``loc`` through declared fields and the mapping keys ``given`` holds; empty where none."""
    path: list[str] = []
    discriminator: Any = None
    for part, held in _held_steps(loc, given):
        if isinstance(annotation, Signature):
            step = _parameter_step(annotation, part)
        else:
            step = _path_step(annotation, discriminator, part, held=held)
        if step is None:
            break
        shown, annotation, discriminator = step
        if shown:
            path.append(str(part))
    return ".".join(path)


def _held_steps(loc: tuple[int | str, ...], given: Any) -> Iterator[tuple[int | str, bool]]:
    """Each part of ``loc`` and whether ``given`` holds it there; nothing after a part it does not hold is held."""
    held = True
    for part in loc:
        held = held and holds_step(given, part)
        if held:
            given = given[part]
        yield part, held


def _parameter_step(signature: Signature, part: int | str) -> tuple[bool, Any, Any] | None:
    """:func:`_path_step` read against ``signature``: the parameter ``part`` names, ``None`` where it names none."""
    parameter = signature.parameters.get(part) if isinstance(part, str) else None
    if parameter is None or parameter.kind is Parameter.VAR_KEYWORD:
        return None
    return True, parameter.annotation, None


def _path_step(annotation: Any, discriminator: Any, part: int | str, *, held: bool) -> tuple[bool, Any, Any] | None:
    """One location ``part`` read against ``annotation``: whether it is shown, and where it leads.

    The step leads to the next annotation and the discriminator it carries; ``None`` where the path
    stops: a mapping's key the value given does not hold (``held``), a key that names no declared
    field, an unknown tag, or a plain union's member.
    """
    if _is_model(annotation):
        field = annotation.model_fields.get(part) if isinstance(part, str) else None
        if field is not None:
            return True, field.annotation, field.discriminator
        if issubclass(annotation, RootModel):
            root = annotation.model_fields["root"]
            return _path_step(root.annotation, root.discriminator, part, held=held)
        return None
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        inner, *metadata = args
        declared = (meta.discriminator for meta in metadata if isinstance(meta, FieldInfo) and meta.discriminator)
        return _path_step(inner, next(declared, discriminator), part, held=held)
    if origin is Union or origin is UnionType:
        members = [member for member in args if member is not type(None)]
        if len(members) == 1:
            return _path_step(members[0], discriminator, part, held=held)
        variant = _tagged_variant(members, discriminator, part)
        return None if variant is None else (False, variant, None)
    return _item_step(origin, args, part, held=held)


def _item_step(origin: Any, args: tuple[Any, ...], part: int | str, *, held: bool) -> tuple[bool, Any, Any] | None:
    """:func:`_path_step` into a list, a set, a tuple or a mapping: the item at ``part``."""
    if isinstance(part, int) and origin in (list, set, frozenset, Sequence, AbstractSet):
        return True, args[0] if args else Any, None
    if isinstance(part, int) and origin is tuple and args:
        variadic = len(args) == 2 and args[1] is Ellipsis
        if variadic or part < len(args):
            return True, args[0] if variadic else args[part], None
    if held and isinstance(part, str) and isinstance(origin, type) and issubclass(origin, Mapping):
        return True, args[-1] if args else Any, None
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


__all__ = [
    "Refusals",
    "read_refusals",
    "refusals_text",
    "refused_fields_text",
    "unknown_field_text",
    "validation_error_fields",
]
