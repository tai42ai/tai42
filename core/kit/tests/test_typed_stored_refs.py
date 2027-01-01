"""The typed stored-reference reader: the positions a type names stored references at, and the walk of a value."""

from __future__ import annotations

import dataclasses
import enum
import typing
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, NamedTuple, TypedDict

import pydantic
import pytest
from pydantic import BaseModel, ConfigDict, Field, Json, JsonValue, RootModel, SecretStr, TypeAdapter
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolKwargsOf

from tai42_kit.typed_stored_refs import (
    Position,
    PositionKind,
    TemplatedTextAt,
    ToolCall,
    field_annotation,
    field_names_stored_refs,
    field_positions,
    field_stored_refs,
    names_stored_refs,
    refused_position,
    stored_ref_positions,
    typed_stored_refs,
)

_TEXT = PositionKind.TEMPLATED_TEXT
_CALL = PositionKind.TOOL_CALL
_UNREADABLE = PositionKind.UNREADABLE
_NOT_READ = PositionKind.NOT_READ

_UNTYPED = "takes a value of any shape, so the stored files it names cannot be read; declare its type"
_UNREAD_KIND = (
    "takes a value of a kind the platform does not read; declare it a templated text, a model, a list, a tuple, "
    "a set, a typed mapping or a scalar"
)
_OPEN_MODEL = "admits fields of no declared type, so the stored files they name cannot be read; declare its fields"


class _Colour(enum.Enum):
    RED = "red"


class _Scalars(BaseModel):
    prompt: TemplatedText
    label: str = "l"
    count: int = 0
    price: Decimal = Decimal(0)
    at: datetime | None = None
    colour: _Colour = _Colour.RED
    mode: Literal["a", "b"] = "a"
    secret: SecretStr | None = None


class _Inner(BaseModel):
    prompt: TemplatedText


class _Outer(BaseModel):
    inner: _Inner
    items: list[_Inner] = Field(default_factory=list)


class _Siblings(BaseModel):
    first: _Inner
    second: _Inner


class _Node(BaseModel):
    text: TemplatedText | None = None
    children: list[_Node] = Field(default_factory=list)


class _Call(BaseModel):
    expr: TemplatedText | None = None
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


class _NullableCall(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any] | None, ToolKwargsOf("tool")] = None


class _Holder(BaseModel):
    calls: list[_Call] = Field(default_factory=list)
    label: str = "l"


def _positions(annotation: Any) -> list[Position]:
    return list(stored_ref_positions(annotation, "f"))


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        (TemplatedText, [Position("f", _TEXT)]),
        (TemplatedText | None, [Position("f", _TEXT)]),
        (list[TemplatedText], [Position("f[]", _TEXT)]),
        (Sequence[TemplatedText], [Position("f[]", _TEXT)]),
        (tuple[TemplatedText, ...], [Position("f[]", _TEXT)]),
        (dict[str, TemplatedText], [Position("f.*", _TEXT)]),
        (Mapping[str, TemplatedText], [Position("f.*", _TEXT)]),
        (_Scalars, [Position("f.prompt", _TEXT)]),
        (_Outer, [Position("f.inner.prompt", _TEXT), Position("f.items[].prompt", _TEXT)]),
        (_Siblings, [Position("f.first.prompt", _TEXT), Position("f.second.prompt", _TEXT)]),
        (_Node, [Position("f.text", _TEXT)]),
        (RootModel[list[TemplatedText]], [Position("f.root[]", _TEXT)]),
        (_Call, [Position("f.expr", _TEXT), Position("f.tool_kwargs", _CALL)]),
        (_NullableCall, [Position("f.tool_kwargs", _CALL)]),
        (Annotated[str, Field(min_length=1)], []),
        (int | None, []),
        (Json[TemplatedText], [Position("f", _TEXT)]),
        (Json[list[TemplatedText]], [Position("f[]", _TEXT)]),
        (set[TemplatedText], [Position("f[]", _TEXT)]),
        (set[str], []),
        (frozenset[str], []),
    ],
    ids=[
        "text",
        "optional-text",
        "list",
        "sequence",
        "tuple",
        "dict",
        "mapping",
        "model-beside-scalars",
        "nested-model",
        "model-reused-in-siblings",
        "recursive-model",
        "root-model",
        "tool-call",
        "nullable-tool-call",
        "constrained-scalar",
        "scalar",
        "json-of-a-text",
        "json-of-a-list-of-texts",
        "set-of-texts",
        "set-of-scalars",
        "frozenset-of-scalars",
    ],
)
def test_each_position_a_type_names_stored_references_at_is_yielded_at_its_path(annotation, expected):
    assert _positions(annotation) == expected


@dataclasses.dataclass
class _DataclassHolder:
    prompt: TemplatedText


@pydantic.dataclasses.dataclass
class _PydanticDataclassHolder:
    prompt: TemplatedText


class _TypedDictHolder(TypedDict):
    prompt: TemplatedText


class _NamedTupleHolder(NamedTuple):
    prompt: TemplatedText


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")

    prompt: TemplatedText


class _AnyWithExtra(BaseModel):
    payload: Any = Field(default=None, json_schema_extra={"x-ui": "code"})


class _JsonAny(BaseModel):
    payload: Json[Any] = None


@pytest.mark.parametrize(
    ("annotation", "position", "kind", "fault"),
    [
        (Any, "f", _UNREADABLE, _UNTYPED),
        (object, "f", _UNREADABLE, _UNTYPED),
        (_AnyWithExtra, "f.payload", _UNREADABLE, _UNTYPED),
        (_JsonAny, "f.payload", _UNREADABLE, _UNTYPED),
        (Json, "f", _UNREADABLE, _UNTYPED),
        (JsonValue, "f", _UNREADABLE, _UNTYPED),
        (dict[str, JsonValue], "f.*", _UNREADABLE, _UNTYPED),
        (JsonValue | None, "f", _UNREADABLE, _UNTYPED),
        (dict[str, Any], "f.*", _UNREADABLE, _UNTYPED),
        (list[Any], "f[]", _UNREADABLE, _UNTYPED),
        (dict, "f.*", _UNREADABLE, _UNTYPED),
        (list, "f[]", _UNREADABLE, _UNTYPED),
        (tuple, "f[]", _UNREADABLE, _UNTYPED),
        (set, "f[]", _UNREADABLE, _UNTYPED),
        (frozenset, "f[]", _UNREADABLE, _UNTYPED),
        (Mapping, "f.*", _UNREADABLE, _UNTYPED),
        (Sequence, "f[]", _UNREADABLE, _UNTYPED),
        (typing.Dict, "f.*", _UNREADABLE, _UNTYPED),  # noqa: UP006 - the bare mapping alias is the input read
        (typing.List, "f[]", _UNREADABLE, _UNTYPED),  # noqa: UP006 - the bare list alias is the input read
        (typing.Set, "f[]", _UNREADABLE, _UNTYPED),  # noqa: UP006 - the bare set alias is the input read
        (typing.FrozenSet, "f[]", _UNREADABLE, _UNTYPED),  # noqa: UP006 - the bare frozen set alias is the input read
        (typing.Tuple, "f[]", _UNREADABLE, _UNTYPED),  # noqa: UP006 - the bare tuple alias is the input read
        (_Open, "f", _UNREADABLE, _OPEN_MODEL),
        (_DataclassHolder, "f", _NOT_READ, _UNREAD_KIND),
        (_PydanticDataclassHolder, "f", _NOT_READ, _UNREAD_KIND),
        (_TypedDictHolder, "f", _NOT_READ, _UNREAD_KIND),
        (_NamedTupleHolder, "f", _NOT_READ, _UNREAD_KIND),
    ],
    ids=[
        "any",
        "object",
        "any-with-a-schema-extra",
        "json-any",
        "bare-json",
        "json-value",
        "mapping-of-json-values",
        "optional-json-value",
        "mapping-of-any",
        "list-of-any",
        "bare-dict",
        "bare-list",
        "bare-tuple",
        "bare-set",
        "bare-frozenset",
        "bare-mapping",
        "bare-sequence",
        "bare-typing-dict",
        "bare-typing-list",
        "bare-typing-set",
        "bare-typing-frozenset",
        "bare-typing-tuple",
        "model-allowing-extra",
        "dataclass",
        "pydantic-dataclass",
        "typed-dict",
        "named-tuple",
    ],
)
def test_each_position_the_platform_does_not_read_is_named_at_its_path_with_its_kind_and_why(
    annotation, position, kind, fault
):
    assert [found for found in _positions(annotation) if found.kind is not _TEXT] == [Position(position, kind, fault)]


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        (_DataclassHolder, ("f", _UNREAD_KIND)),
        (_DataclassHolder | None, ("f", _UNREAD_KIND)),
        (_PydanticDataclassHolder, ("f", _UNREAD_KIND)),
        (_TypedDictHolder, ("f", _UNREAD_KIND)),
        (_NamedTupleHolder, ("f", _UNREAD_KIND)),
        (TemplatedText | _DataclassHolder, ("f", _UNREAD_KIND)),
        (TemplatedText | dict[str, Any] | _DataclassHolder, ("f", _UNREAD_KIND)),
        (dict[str, Any], None),
        (Any, None),
        (dict, None),
        (Json, None),
        (JsonValue, None),
        (frozenset[str], None),
        (TemplatedText | dict[str, Any], ("f.*", _UNTYPED)),
        (TemplatedText | JsonValue, ("f", _UNTYPED)),
        (TemplatedText | dict, ("f.*", _UNTYPED)),
        (_Open, ("f", _OPEN_MODEL)),
        (TemplatedText | None, None),
        (int, None),
    ],
    ids=[
        "dataclass",
        "optional-dataclass",
        "pydantic-dataclass",
        "typed-dict",
        "named-tuple",
        "dataclass-beside-a-text",
        "dataclass-after-an-untyped-mapping-beside-a-text",
        "untyped-mapping-alone",
        "any-alone",
        "bare-dict-alone",
        "bare-json-alone",
        "json-value-alone",
        "frozenset-of-scalars",
        "untyped-mapping-beside-a-text",
        "json-value-beside-a-text",
        "bare-dict-beside-a-text",
        "model-allowing-extra",
        "text",
        "scalar",
    ],
)
def test_a_kind_not_read_is_refused_wherever_it_sits_and_an_untyped_position_only_beside_a_declared_one(
    annotation, expected
):
    assert refused_position(annotation, "f") == expected


class _MarkedInUnion(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] | None = None


class _MarkedInList(BaseModel):
    tool: str | None = None
    calls: list[Annotated[dict[str, Any], ToolKwargsOf("tool")]] = Field(default_factory=list)


class _MarkedText(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[str, ToolKwargsOf("tool")] = ""


class _AbsentSibling(BaseModel):
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


class _NumberSibling(BaseModel):
    tool: int = 0
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


class _AliasNamedSibling(BaseModel):
    tool: str | None = Field(default=None, alias="toolName")
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("toolName")] = Field(default_factory=dict)


class _AliasedSibling(BaseModel):
    tool: str | None = Field(default=None, alias="toolName")
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


_OFF_FIELD = (
    "carries the tool-kwargs mark inside its type rather than on the whole field, so the stored files it names "
    "cannot be read; mark the whole field's type"
)
_NO_MAPPING = (
    "carries the tool-kwargs mark on a field that is no mapping, so the stored files it names cannot be read; "
    "declare it a mapping"
)
_LONE_PAIR = (
    "carries the tool-kwargs mark on a value read on its own, with no tool field beside it, so the stored files "
    "it names cannot be read; hold the tool and its kwargs as two fields of one model"
)


def _sibling_fault(tool_field: str) -> str:
    return (
        f"takes the kwargs of the tool its sibling {tool_field!r} names, and that sibling is no string field, "
        f"so the stored files it names cannot be read; declare {tool_field!r} a string field beside it"
    )


@pytest.mark.parametrize(
    ("annotation", "position", "fault"),
    [
        (_MarkedInUnion, "f.tool_kwargs", _OFF_FIELD),
        (_MarkedInList, "f.calls[]", _OFF_FIELD),
        (_MarkedText, "f.tool_kwargs", _NO_MAPPING),
        (_AbsentSibling, "f.tool_kwargs", _sibling_fault("tool")),
        (_NumberSibling, "f.tool_kwargs", _sibling_fault("tool")),
        (_AliasNamedSibling, "f.tool_kwargs", _sibling_fault("toolName")),
    ],
    ids=["in-a-union", "in-a-list-item", "on-no-mapping", "absent-sibling", "number-sibling", "sibling-by-alias"],
)
def test_a_tool_call_mark_the_platform_cannot_read_is_a_tool_call_carrying_its_fault(annotation, position, fault):
    assert _positions(annotation) == [Position(position, _CALL, fault)]
    assert refused_position(annotation, "f") == (position, fault)
    assert names_stored_refs(annotation) is True


def test_a_tool_call_mark_on_a_value_read_on_its_own_is_a_tool_call_carrying_its_fault():
    marked = Annotated[dict[str, Any], ToolKwargsOf("tool")]
    assert _positions(marked) == [Position("f", _CALL, _LONE_PAIR)]
    assert refused_position(marked, "f") == ("f", _LONE_PAIR)
    assert names_stored_refs(marked) is True


def test_a_sibling_named_by_its_field_name_is_read_whatever_its_alias():
    assert _positions(_AliasedSibling) == [Position("f.tool_kwargs", _CALL)]


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        (_Call, True),
        (list[_Holder], True),
        (TemplatedText | None, True),
        (dict[str, Any], False),
        (int, False),
        (_DataclassHolder | None, False),
        (frozenset[str], False),
        (JsonValue, False),
    ],
    ids=[
        "tool-call",
        "nested-tool-call",
        "templated-text",
        "untyped",
        "scalar",
        "dataclass",
        "frozenset-of-scalars",
        "json-value",
    ],
)
def test_a_type_names_stored_refs_where_it_holds_a_templated_text_or_a_declared_tool_call(annotation, expected):
    assert names_stored_refs(annotation) is expected


class _Constrained(BaseModel):
    name: Annotated[str, Field(min_length=2)]


def test_a_field_s_annotation_carries_its_metadata_so_it_validates_with_its_constraints():
    annotation = field_annotation(_Constrained.model_fields["name"])
    with pytest.raises(pydantic.ValidationError, match="at least 2 characters"):
        TypeAdapter(annotation).validate_python("a")


def _walk(annotation: Any, value: Any, path: str = "") -> list[TemplatedTextAt | ToolCall]:
    return list(typed_stored_refs(TypeAdapter(annotation).validate_python(value), path))


def test_each_templated_text_is_yielded_at_its_dotted_and_indexed_path_in_document_order():
    value = {"inner": {"prompt": {"id": "x/a"}}, "items": [{"prompt": {"id": "x/b"}}, {"prompt": {"id": "x/c"}}]}
    assert _walk(_Outer, value, "f") == [
        TemplatedTextAt(path="f.inner.prompt", text=TemplatedText(id="x/a")),
        TemplatedTextAt(path="f.items[0].prompt", text=TemplatedText(id="x/b")),
        TemplatedTextAt(path="f.items[1].prompt", text=TemplatedText(id="x/c")),
    ]


def test_a_declared_tool_call_is_yielded_with_its_tool_and_kwargs_unentered_in_document_order():
    value = {"expr": {"id": "x/a"}, "tool": "render", "tool_kwargs": {"items": [{"id": "x/b"}]}}
    assert _walk(_Call, value) == [
        TemplatedTextAt(path="expr", text=TemplatedText(id="x/a")),
        ToolCall(path="", tool="render", kwargs={"items": [{"id": "x/b"}]}),
    ]


def test_a_tool_call_nested_in_a_list_is_yielded_at_its_holder_s_path():
    value = {"calls": [{"tool": "a"}, {"tool": "b", "tool_kwargs": {"k": 1}}]}
    assert _walk(_Holder, value, "field") == [
        ToolCall(path="field.calls[0]", tool="a", kwargs={}),
        ToolCall(path="field.calls[1]", tool="b", kwargs={"k": 1}),
    ]


def test_null_kwargs_are_read_as_a_call_with_no_kwargs():
    assert _walk(_NullableCall, {"tool": "t", "tool_kwargs": None}) == [ToolCall(path="", tool="t", kwargs={})]


def test_no_tool_and_no_kwargs_names_nothing():
    assert _walk(_Call, {}) == []


@pytest.mark.parametrize(("path", "named"), [("", "tool_kwargs"), ("field", "field.tool_kwargs")])
def test_kwargs_without_a_tool_are_refused_naming_the_path(path: str, named: str):
    with pytest.raises(ValueError, match=f"^{named} without a tool$"):
        _walk(_Call, {"tool_kwargs": {"k": 1}}, path)


def test_a_tool_sibling_holding_no_tool_name_is_refused_naming_it():
    with pytest.raises(ValueError, match=r"^f\.tool is no tool name$"):
        _walk(_NumberSibling, {"tool": 3}, "f")


def test_a_set_of_scalars_names_nothing():
    assert _walk(frozenset[str], ["a", "b"], "f") == []


def test_a_json_string_is_read_as_the_value_it_parses_to():
    assert _walk(Json[list[TemplatedText]], '[{"id": "t/one"}]', "p") == [
        TemplatedTextAt(path="p[0]", text=TemplatedText(id="t/one"))
    ]


_MARKED = Annotated[dict[str, Any], ToolKwargsOf("tool")]
_PAIR_FIELDS: dict[str, Any] = {"tool": str | None, "tool_kwargs": _MARKED}


def test_a_record_s_own_tool_call_pair_is_a_tool_call_at_the_marked_field_s_path():
    assert list(field_positions(_PAIR_FIELDS, "tool_kwargs", "")) == [Position("tool_kwargs", _CALL)]
    assert list(field_positions(_PAIR_FIELDS, "tool_kwargs", "r")) == [Position("r.tool_kwargs", _CALL)]


@pytest.mark.parametrize(
    "fields",
    [{"tool_kwargs": _MARKED}, {"tool": int, "tool_kwargs": _MARKED}],
    ids=["absent-sibling", "number-sibling"],
)
def test_a_record_s_pair_whose_tool_field_is_no_string_field_is_one_tool_call_carrying_the_sibling_fault(fields):
    assert list(field_positions(fields, "tool_kwargs", "")) == [Position("tool_kwargs", _CALL, _sibling_fault("tool"))]


@pytest.mark.parametrize("shape", [list[Any], str], ids=["list-of-any", "string"])
def test_a_record_s_marked_field_that_is_no_mapping_is_one_tool_call_carrying_its_fault(shape):
    fields = {"tool": str, "tool_kwargs": Annotated[shape, ToolKwargsOf("tool")]}
    assert list(field_positions(fields, "tool_kwargs", "")) == [Position("tool_kwargs", _CALL, _NO_MAPPING)]


@pytest.mark.parametrize(
    ("fields", "name", "expected"),
    [
        (_PAIR_FIELDS, "tool_kwargs", True),
        (_PAIR_FIELDS, "tool", False),
        ({"payload": Any}, "payload", False),
        ({"payload": TemplatedText | dict[str, Any]}, "payload", True),
    ],
    ids=["tool-call", "its-tool-field", "untyped", "text-beside-an-untyped-mapping"],
)
def test_a_record_s_field_names_stored_refs_where_it_holds_a_text_or_a_declared_tool_call(fields, name, expected):
    assert field_names_stored_refs(fields, name) is expected


@pytest.mark.parametrize(
    ("fields", "fault"),
    [
        ({"tool_kwargs": _MARKED}, _sibling_fault("tool")),
        ({"tool": str | None, "tool_kwargs": Annotated[list[Any], ToolKwargsOf("tool")]}, _NO_MAPPING),
        ({name: field_annotation(field) for name, field in _MarkedInUnion.model_fields.items()}, _OFF_FIELD),
    ],
    ids=["absent-sibling", "on-no-mapping", "in-a-union"],
)
def test_a_record_s_tool_call_the_platform_cannot_read_is_refused_naming_its_position(fields, fault):
    with pytest.raises(ValueError, match=r"^tool_kwargs ") as caught:
        field_names_stored_refs(fields, "tool_kwargs")
    assert str(caught.value) == f"tool_kwargs {fault}"


def test_a_record_s_field_of_a_kind_the_platform_does_not_read_is_refused_naming_its_position():
    with pytest.raises(ValueError, match=r"^holder ") as caught:
        field_names_stored_refs({"holder": _DataclassHolder, "note": TemplatedText | None}, "holder")
    assert str(caught.value) == f"holder {_UNREAD_KIND}"


def test_a_record_s_unmarked_field_is_classified_at_its_own_path():
    fields = {"prompt": list[TemplatedText]}
    assert list(field_positions(fields, "prompt", "r")) == [Position("r.prompt[]", _TEXT)]


def _record_walk(fields: dict[str, Any], values: dict[str, Any], name: str) -> list[TemplatedTextAt | ToolCall]:
    return list(field_stored_refs(fields, values, name, ""))


def test_a_record_s_own_pair_walks_to_a_tool_call_at_the_record_s_path():
    values = {"tool": "render", "tool_kwargs": {"items": [{"id": "x/private"}]}}
    assert _record_walk(_PAIR_FIELDS, values, "tool_kwargs") == [
        ToolCall(path="", tool="render", kwargs={"items": [{"id": "x/private"}]})
    ]


def test_a_record_s_unmarked_field_walks_at_its_own_path():
    text = TemplatedText(id="x/a")
    assert list(field_stored_refs({"prompt": TemplatedText}, {"prompt": text}, "prompt", "r")) == [
        TemplatedTextAt(path="r.prompt", text=text)
    ]


@pytest.mark.parametrize(
    ("fields", "values", "refusal"),
    [
        (_PAIR_FIELDS, {"tool": 5, "tool_kwargs": {}}, "tool is no tool name"),
        (_PAIR_FIELDS, {"tool_kwargs": {"k": 1}}, "tool_kwargs without a tool"),
    ],
    ids=["number-tool", "no-tool"],
)
def test_a_record_s_pair_the_walk_cannot_read_is_refused_naming_it(fields, values, refusal):
    with pytest.raises(ValueError, match=f"^{refusal}$"):
        _record_walk(fields, values, "tool_kwargs")
