"""The positions of a typed value that name stored references, and the references a validated value names there.

A templated text names stored references; so do the kwargs of a tool call a record declares with
``ToolKwargsOf``, read over the tool its string sibling field names. The unit read is a record: a
model's fields, or a tool input's fields with the values given. A value read on its own is read as
the registry reads a setting. The platform reads: a templated text; a ``BaseModel`` that does not
allow extra fields, by its fields; a ``list``, ``tuple``, ``Sequence`` or set by its items; a ``dict``
or ``Mapping`` by its values; a union by its members. A scalar leaf names nothing. A position that takes
a value of any shape is unreadable; any other position is not read; :func:`stored_ref_positions` names both.
"""

from __future__ import annotations

import enum
import functools
import types
from collections.abc import Iterable, Iterator, Mapping, MutableSet, Sequence, Set
from typing import Annotated, Any, Literal, NamedTuple, Union, get_args, get_origin

from pydantic import BaseModel, Json, JsonValue, PydanticSchemaGenerationError, TypeAdapter
from pydantic.errors import PydanticInvalidForJsonSchema
from pydantic.fields import FieldInfo
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolKwargsOf

_SEQUENCE_ORIGINS = frozenset({list, tuple, Sequence, set, frozenset, Set, MutableSet})
_MAPPING_ORIGINS = frozenset({dict, Mapping})
_SCALAR_JSON_TYPES = frozenset({"string", "integer", "number", "boolean", "null"})

_UNTYPED = "takes a value of any shape, so the stored files it names cannot be read; declare its type"
_UNREAD_KIND = (
    "takes a value of a kind the platform does not read; declare it a templated text, a model, a list, a tuple, "
    "a set, a typed mapping or a scalar"
)
_OPEN_MODEL = "admits fields of no declared type, so the stored files they name cannot be read; declare its fields"
_OFF_FIELD = (
    "carries the tool-kwargs mark inside its type rather than on the whole field, so the stored files it names "
    "cannot be read; mark the whole field's type"
)
_LONE_PAIR = (
    "carries the tool-kwargs mark on a value read on its own, with no tool field beside it, so the stored files "
    "it names cannot be read; hold the tool and its kwargs as two fields of one model"
)
_NO_MAPPING = (
    "carries the tool-kwargs mark on a field that is no mapping, so the stored files it names cannot be read; "
    "declare it a mapping"
)


def _tool_sibling_fault(tool_field: str) -> str:
    return (
        f"takes the kwargs of the tool its sibling {tool_field!r} names, and that sibling is no string field, "
        f"so the stored files it names cannot be read; declare {tool_field!r} a string field beside it"
    )


class PositionKind(enum.Enum):
    """What a position of a type is to the platform's read of stored references.

    An ``UNREADABLE`` position takes a value of any shape: the raw value passes through as plain data
    and holds no reference. A ``NOT_READ`` position takes a value of a kind the walk does
    not enter: the value is validated against its declared content and may hold one.
    """

    TEMPLATED_TEXT = "templated text"
    TOOL_CALL = "tool call"
    UNREADABLE = "unreadable"
    NOT_READ = "not read"


class Position(NamedTuple):
    """A position of a type and what it declares; ``fault`` says why the platform cannot read it.

    A ``TOOL_CALL`` with a non-empty ``fault`` is a declared tool call the platform cannot read; an
    ``UNREADABLE`` or ``NOT_READ`` position always carries its fault.
    """

    path: str
    kind: PositionKind
    fault: str = ""


class TemplatedTextAt(NamedTuple):
    """A templated text a value holds, at its path."""

    path: str
    text: TemplatedText


class ToolCall(NamedTuple):
    """A call of ``tool`` with ``kwargs`` a model declares, at the path of the model holding it."""

    path: str
    tool: str
    kwargs: dict[str, Any]


def field_annotation(field: FieldInfo) -> Any:
    """The annotation a model field validates against: its type with each of its metadata items re-attached."""
    annotation: Any = field.annotation
    for meta in field.metadata:
        annotation = Annotated[annotation, meta]
    return annotation


def _joined_path(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _stripped(annotation: Any) -> Any:
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    return annotation


def _members(annotation: Any) -> list[Any]:
    """The union members of an annotation, each stripped of its metadata; the annotation alone when no union."""
    annotation = _stripped(annotation)
    origin = get_origin(annotation)
    members = get_args(annotation) if origin is Union or origin is types.UnionType else (annotation,)
    return [_stripped(member) for member in members]


def _split_marker(annotation: Any) -> tuple[Any, ToolKwargsOf | None]:
    """The annotation under its top metadata layers, and the ``ToolKwargsOf`` among that metadata, if any."""
    marker: ToolKwargsOf | None = None
    while get_origin(annotation) is Annotated:
        inner, *meta = get_args(annotation)
        marker = next((item for item in meta if isinstance(item, ToolKwargsOf)), marker)
        annotation = inner
    return annotation, marker


def _is_string_field(annotation: Any) -> bool:
    members = set(_members(annotation))
    return str in members and members <= {str, type(None)}


def _is_mapping(annotation: Any) -> bool:
    members = [member for member in _members(annotation) if member is not type(None)]
    return bool(members) and all(
        member in _MAPPING_ORIGINS or get_origin(member) in _MAPPING_ORIGINS for member in members
    )


def _is_scalar_schema(schema: Mapping[str, Any]) -> bool:
    if "contentSchema" in schema:
        return False
    if "enum" in schema or "const" in schema:
        return True
    kinds = schema.get("type")
    if isinstance(kinds, str):
        return kinds in _SCALAR_JSON_TYPES
    if isinstance(kinds, list):
        return bool(kinds) and set(kinds) <= _SCALAR_JSON_TYPES
    members = schema.get("anyOf") or schema.get("oneOf")
    return bool(members) and all(_is_scalar_schema(member) for member in members)


@functools.cache
def _is_scalar(leaf: type) -> bool:
    """Whether pydantic reads ``leaf`` from a JSON scalar; a type it gives no JSON schema is no scalar.

    A string whose content is parsed into a value (``contentSchema``) is no leaf: the leaf is what the
    content parses to, which its schema does not declare.
    """
    try:
        schema = TypeAdapter(leaf).json_schema()
    except (PydanticSchemaGenerationError, PydanticInvalidForJsonSchema):
        return False
    return _is_scalar_schema(schema)


def _model_field_annotations(model: type[BaseModel]) -> dict[str, Any]:
    return {name: field_annotation(field) for name, field in model.model_fields.items()}


def _tool_call_positions(
    fields: Mapping[str, Any], inner: Any, marker: ToolKwargsOf, field_path: str
) -> Iterator[Position]:
    sibling = fields.get(marker.tool_field)
    if sibling is None or not _is_string_field(sibling):
        fault = _tool_sibling_fault(marker.tool_field)
    elif not _is_mapping(inner):
        fault = _NO_MAPPING
    else:
        fault = ""
    yield Position(field_path, PositionKind.TOOL_CALL, fault)


def _model_positions(model: type[BaseModel], path: str, seen: frozenset[type[BaseModel]]) -> Iterator[Position]:
    if model.model_config.get("extra") == "allow":
        yield Position(path, PositionKind.UNREADABLE, _OPEN_MODEL)
    if model in seen:
        return
    fields = _model_field_annotations(model)
    for name in fields:
        yield from _field_positions(fields, name, path, seen | {model})


def _field_positions(
    fields: Mapping[str, Any], name: str, path: str, seen: frozenset[type[BaseModel]]
) -> Iterator[Position]:
    annotation = fields[name]
    inner, marker = _split_marker(annotation)
    field_path = _joined_path(path, name)
    if marker is None:
        return _positions(annotation, field_path, seen)
    return _tool_call_positions(fields, inner, marker, field_path)


def _generic_positions(
    origin: Any, args: tuple[Any, ...], path: str, seen: frozenset[type[BaseModel]]
) -> Iterator[Position]:
    if origin is Annotated:
        if any(isinstance(meta, ToolKwargsOf) for meta in args[1:]):
            yield Position(path, PositionKind.TOOL_CALL, _OFF_FIELD)
        else:
            yield from _positions(args[0], path, seen)
    elif origin is Literal:
        return
    elif origin is Union or origin is types.UnionType:
        for member in args:
            yield from _positions(member, path, seen)
    elif origin in _SEQUENCE_ORIGINS:
        for item in args or (Any,):
            if item is not Ellipsis:
                yield from _positions(item, f"{path}[]", seen)
    elif origin in _MAPPING_ORIGINS:
        yield from _positions(args[1] if len(args) == 2 else Any, f"{path}.*", seen)
    else:
        yield Position(path, PositionKind.NOT_READ, _UNREAD_KIND)


def _type_positions(annotation: type, path: str, seen: frozenset[type[BaseModel]]) -> Iterator[Position]:
    if annotation in _SEQUENCE_ORIGINS or annotation in _MAPPING_ORIGINS:
        yield from _generic_positions(annotation, (), path, seen)
    elif issubclass(annotation, TemplatedText):
        yield Position(path, PositionKind.TEMPLATED_TEXT)
    elif issubclass(annotation, BaseModel):
        yield from _model_positions(annotation, path, seen)
    elif not _is_scalar(annotation):
        yield Position(path, PositionKind.NOT_READ, _UNREAD_KIND)


def _positions(annotation: Any, path: str, seen: frozenset[type[BaseModel]]) -> Iterator[Position]:
    if annotation is Any or annotation is object or annotation is Json or annotation is JsonValue:
        yield Position(path, PositionKind.UNREADABLE, _UNTYPED)
        return
    origin = get_origin(annotation)
    if origin is not None:
        yield from _generic_positions(origin, get_args(annotation), path, seen)
    elif isinstance(annotation, type):
        yield from _type_positions(annotation, path, seen)
    else:
        yield Position(path, PositionKind.NOT_READ, _UNREAD_KIND)


def _names_stored_refs_at(positions: Iterable[Position]) -> bool:
    return any(position.kind in (PositionKind.TEMPLATED_TEXT, PositionKind.TOOL_CALL) for position in positions)


def stored_ref_positions(annotation: Any, path: str) -> Iterator[Position]:
    """Each position of ``annotation`` that names stored references or that the platform cannot read, at ``path``.

    A scalar leaf yields nothing. A model met again inside itself is not entered again. A value read on
    its own has no tool field beside it, so a tool-kwargs mark on the whole annotation is unreadable.
    """
    _, marker = _split_marker(annotation)
    if marker is not None:
        return iter((Position(path, PositionKind.TOOL_CALL, _LONE_PAIR),))
    return _positions(annotation, path, frozenset())


def field_positions(fields: Mapping[str, Any], name: str, path: str) -> Iterator[Position]:
    """Each position of field ``name`` of a record whose fields are ``fields`` (name to annotation), at ``path``.

    ``path`` is the record's; a tool call the field declares is at the field's path, its tool the
    sibling field its mark names.
    """
    return _field_positions(fields, name, path, frozenset())


def field_names_stored_refs(fields: Mapping[str, Any], name: str) -> bool:
    """Whether field ``name`` of a record whose fields are ``fields`` can name a stored reference.

    Raises ``ValueError`` naming the position and why for a tool call the field declares that the
    platform cannot read and for a position of a kind the platform does not read; an untyped position
    beside the declared ones counts for nothing.
    """
    positions = list(field_positions(fields, name, ""))
    for position in positions:
        if position.kind is PositionKind.NOT_READ or (position.kind is PositionKind.TOOL_CALL and position.fault):
            raise ValueError(f"{position.path} {position.fault}")
    return _names_stored_refs_at(positions)


def names_stored_refs(annotation: Any) -> bool:
    """Whether a value of ``annotation`` can name a stored reference: a templated text or a declared tool call."""
    return _names_stored_refs_at(stored_ref_positions(annotation, ""))


def refused_position(annotation: Any, path: str) -> tuple[str, str] | None:
    """The first position of ``annotation`` a registration refuses, as ``(path, fault)``, or ``None``.

    A kind the platform does not read is refused wherever it sits, because its validated value may
    hold a reference the walk never reaches; an untyped position, an open model or a faulted tool call
    only where the annotation names a stored reference, because an untyped value passes through unread
    and holds none.
    """
    positions = list(stored_ref_positions(annotation, path))
    not_read = next((position for position in positions if position.kind is PositionKind.NOT_READ), None)
    if not_read is not None:
        return not_read.path, not_read.fault
    if not _names_stored_refs_at(positions):
        return None
    return next(((position.path, position.fault) for position in positions if position.fault), None)


def _tool_call(values: Mapping[str, Any], name: str, marker: ToolKwargsOf, path: str) -> ToolCall | None:
    raw = values.get(name)
    tool = values.get(marker.tool_field)
    if not isinstance(tool, str | None):
        raise ValueError(f"{_joined_path(path, marker.tool_field)} is no tool name")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
    kwargs = raw or {}
    if tool:
        return ToolCall(path=path, tool=tool, kwargs=dict(kwargs))
    if kwargs:
        raise ValueError(f"{_joined_path(path, name)} without a tool")
    return None


def field_stored_refs(
    fields: Mapping[str, Any], values: Mapping[str, Any], name: str, path: str
) -> Iterator[TemplatedTextAt | ToolCall]:
    """Every templated text and tool call field ``name`` of a record holds, read in its record.

    ``fields`` maps the record's field names to their annotations, ``values`` to their values, the
    field's own validated; ``path`` is the record's. The record's fields are ones the classifier
    accepted, so a marked field's sibling is a string field and a marked value is a mapping or ``None``.
    A tool call is read with its tool sibling's value, and refused as :func:`typed_stored_refs` says.
    """
    _, marker = _split_marker(fields[name])
    if marker is None:
        return typed_stored_refs(values[name], _joined_path(path, name))
    call = _tool_call(values, name, marker, path)
    return iter(() if call is None else (call,))


def _model_refs(value: BaseModel, path: str) -> Iterator[TemplatedTextAt | ToolCall]:
    fields = _model_field_annotations(type(value))
    values = {name: getattr(value, name) for name in fields}
    for name in fields:
        yield from field_stored_refs(fields, values, name, path)


def typed_stored_refs(value: Any, path: str) -> Iterator[TemplatedTextAt | ToolCall]:
    """Every templated text and tool call the validated ``value`` holds, in document order.

    The value's type is one the classifier accepted, so a marked field's sibling is a string field
    and a marked value is a mapping or ``None``. A tool call's kwargs are not entered: they are read
    over its tool. Kwargs given with no tool and a tool sibling that holds no tool name raise
    ``ValueError`` naming the path.
    """
    if isinstance(value, TemplatedText):
        yield TemplatedTextAt(path=path, text=value)
    elif isinstance(value, BaseModel):
        yield from _model_refs(value, path)
    elif isinstance(value, list | tuple | set | frozenset):
        for index, item in enumerate(value):
            yield from typed_stored_refs(item, f"{path}[{index}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from typed_stored_refs(item, _joined_path(path, str(key)))


__all__ = [
    "Position",
    "PositionKind",
    "TemplatedTextAt",
    "ToolCall",
    "field_annotation",
    "field_names_stored_refs",
    "field_positions",
    "field_stored_refs",
    "names_stored_refs",
    "refused_position",
    "stored_ref_positions",
    "typed_stored_refs",
]
