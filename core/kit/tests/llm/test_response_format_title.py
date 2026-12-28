"""The title rule: a JSON-Schema ``response_format``, its ``$ref``s resolved, names its output by its titles."""

from __future__ import annotations

from typing import Any, cast

import pytest
from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel

from tai42_kit.llm.structured import (
    InvalidResponseFormatError,
    plan_structured_output,
    resolved_response_format,
    response_format_title,
)
from tai42_kit.utils.data.json_schema_util import InvalidJsonSchemaError

_TOP = r"^response_format needs a top-level title$"


def _title(schema: dict[str, Any]) -> str:
    return response_format_title(resolved_response_format(schema))


def _object(title: str | None = None, **properties: Any) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties or {"v": {"type": "string"}}}
    if title is not None:
        schema["title"] = title
    return schema


def test_the_top_level_title_is_the_name() -> None:
    assert _title(_object("Answer")) == "Answer"


@pytest.mark.parametrize("title", [None, "", "   "])
def test_a_missing_or_blank_top_level_title_is_refused(title: Any) -> None:
    schema = _object()
    if title is not None:
        schema["title"] = title
    with pytest.raises(InvalidResponseFormatError, match=_TOP):
        _title(schema)


def test_a_root_ref_takes_the_title_of_what_it_points_at() -> None:
    schema = {"$ref": "#/$defs/Node", "$defs": {"Node": _object("Node")}}
    assert _title(schema) == "Node"


def test_an_authored_title_beside_a_root_ref_wins() -> None:
    schema = {"title": "Either", "$ref": "#/$defs/Node", "$defs": {"Node": _object("Node")}}
    assert _title(schema) == "Either"


_RULES = "response_format: JSON schema breaks the JSON Schema rules"
_PROPERTY_X = "response_format: JSON schema property 'x' breaks the JSON Schema rules"
_OUTSIDE = (
    "does not resolve: it names a schema outside this one, and no schema is fetched — inline it or move it under $defs"
)
_CYCLE = (
    "forms a cycle of references that never descends into the instance, "
    "so checking an instance that follows it would never end"
)


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        (
            {"$ref": "#/$defs/Missing", "$defs": {}},
            f"{_RULES} at $ref: $ref '#/$defs/Missing' does not resolve: nothing at '/$defs/Missing'",
        ),
        (
            _object("T", x={"$ref": "#/$defs/Missing"}) | {"$defs": {}},
            f"{_PROPERTY_X}: $ref '#/$defs/Missing' does not resolve: nothing at '/$defs/Missing'",
        ),
        ({"$ref": "https://example.test/schema"}, f"{_RULES} at $ref: $ref 'https://example.test/schema' {_OUTSIDE}"),
        (
            _object("T", x={"$ref": "https://example.test/schema"}),
            f"{_PROPERTY_X}: $ref 'https://example.test/schema' {_OUTSIDE}",
        ),
        (
            _object("T", x={"$ref": "#/additionalProperties/x"}) | {"additionalProperties": False},
            f"{_PROPERTY_X}: $ref '#/additionalProperties/x' does not resolve: nothing at '/additionalProperties/x'",
        ),
        (_object("T", x={"$ref": 5}), f"{_PROPERTY_X}: 5 is not of type 'string'"),
        (_object("T") | {"type": "strng"}, f"{_RULES} at type: 'strng' is not valid under any of the given schemas"),
        (_object("T") | {"title": 7}, f"{_RULES} at title: 7 is not of type 'string'"),
        (
            {"title": "Pick", "oneOf": [_object("A"), "not a schema"]},
            f"{_RULES} at oneOf/1: 'not a schema' is not of type 'object', 'boolean'",
        ),
        (
            {"$ref": "#/$defs/A", "$defs": {"A": {"$ref": "#/$defs/A"}}},
            f"{_RULES} at $defs/A/$ref: $ref '#/$defs/A' {_CYCLE}",
        ),
        ({"title": "Pick", "oneOf": [{"$ref": "#"}]}, f"{_RULES} at oneOf/0/$ref: $ref '#' {_CYCLE}"),
    ],
    ids=[
        "missing at the root",
        "missing under properties",
        "external at the root",
        "external under properties",
        "through a scalar",
        "a ref that is no string",
        "a malformed dict with no ref",
        "a title that is no string",
        "a oneOf variant that is no schema",
        "a root ref that comes back round",
        "a oneOf that refers back into itself",
    ],
)
def test_a_dict_that_breaks_the_json_schema_rules_is_refused_with_the_checks_text(
    schema: dict[str, Any], message: str
) -> None:
    with pytest.raises(InvalidResponseFormatError) as raised:
        resolved_response_format(schema)

    assert raised.value.args == (message,)
    assert isinstance(raised.value.__cause__, InvalidJsonSchemaError)


_UNINLINABLE = (
    "response_format: its $refs cannot be inlined: write each as a path of plain names from the root, "
    "such as #/$defs/Item, use $ref as no property's name and no key of a value, and keep their chain short"
)


def _ref_chain(length: int) -> dict[str, Any]:
    links = {f"d{index}": {"$ref": f"#/$defs/d{index + 1}"} for index in range(length)}
    return _object("T", x={"$ref": "#/$defs/d0"}) | {"$defs": {**links, f"d{length}": {"type": "string"}}}


@pytest.mark.parametrize(
    "schema",
    [
        _object("T", x={"$ref": "#A"}) | {"$defs": {"a": {"$anchor": "A", "type": "string"}}},
        _object("T", **{"$ref": {"type": "string"}}),
        _object("T", x={"enum": [{"$ref": 5}]}),
        _ref_chain(1000),
    ],
    ids=[
        "to an anchor",
        "a property named $ref",
        "a $ref key of a value",
        "a chain too deep",
    ],
)
def test_refs_the_resolver_cannot_inline_are_refused_with_the_kits_one_text(schema: dict[str, Any]) -> None:
    with pytest.raises(InvalidResponseFormatError) as raised:
        resolved_response_format(schema)

    assert raised.value.args == (_UNINLINABLE,)
    assert raised.value.__cause__ is not None


def test_the_resolved_shape_inlines_every_ref_and_leaves_the_authored_dict_as_it_is() -> None:
    schema = {"title": "T", "type": "object", "properties": {"x": {"$ref": "#/$defs/X"}}, "$defs": {"X": _object("X")}}

    resolved = resolved_response_format(schema)

    assert resolved["properties"]["x"] == _object("X")
    assert schema["properties"]["x"] == {"$ref": "#/$defs/X"}


def test_a_ref_through_an_escaped_name_is_inlined() -> None:
    schema = _object("T", x={"$ref": "#/$defs/a~1b"}) | {"$defs": {"a/b": {"type": "string"}}}

    assert resolved_response_format(schema)["properties"]["x"] == {"type": "string"}


def test_every_one_of_variant_titled_passes() -> None:
    schema = {"title": "Pick", "oneOf": [_object("A"), _object("B")]}
    assert _title(schema) == "Pick"


@pytest.mark.parametrize("variant", [_object(), _object("")])
def test_an_untitled_one_of_variant_is_refused_by_its_place(variant: Any) -> None:
    schema = {"title": "Pick", "oneOf": [_object("A"), variant]}
    with pytest.raises(InvalidResponseFormatError, match=r"^response_format oneOf variant 1 needs a non-empty title$"):
        _title(schema)


def test_a_nested_one_of_counts_its_leaves() -> None:
    schema = {"title": "Pick", "oneOf": [_object("A"), {"title": "Group", "oneOf": [_object("B"), _object()]}]}
    with pytest.raises(InvalidResponseFormatError, match=r"^response_format oneOf variant 2 needs a non-empty title$"):
        _title(schema)


def test_an_object_schema_carrying_a_one_of_is_one_leaf_named_by_its_own_title() -> None:
    schema = {**_object("Pick"), "oneOf": [{"required": ["v"]}, _object()]}
    assert _title(schema) == "Pick"


def test_a_ref_variant_takes_the_title_of_what_it_points_at() -> None:
    schema = {
        "title": "Pick",
        "oneOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/Both"}],
        "$defs": {"A": _object("A"), "Both": {"oneOf": [_object("B"), _object("C")]}},
    }
    assert _title(schema) == "Pick"


def test_a_ref_variant_pointing_at_an_untitled_schema_is_refused() -> None:
    schema = {"title": "Pick", "oneOf": [{"$ref": "#/$defs/A"}], "$defs": {"A": _object()}}
    with pytest.raises(InvalidResponseFormatError, match=r"^response_format oneOf variant 0 needs a non-empty title$"):
        _title(schema)


def test_a_root_ref_to_a_one_of_has_its_variants_checked() -> None:
    schema = {"title": "Pick", "$ref": "#/$defs/U", "$defs": {"U": {"oneOf": [_object("A"), _object()]}}}
    with pytest.raises(InvalidResponseFormatError, match=r"^response_format oneOf variant 1 needs a non-empty title$"):
        _title(schema)


def test_a_ref_into_an_array_index_resolves() -> None:
    schema = {"title": "Pick", "oneOf": [_object("A"), {"$ref": "#/oneOf/0"}]}
    assert _title(schema) == "Pick"


class _Fake:
    def __init__(self) -> None:
        self.profile: dict[str, Any] = {}
        self.model_name = "fake-model"


def test_the_plan_refuses_an_untitled_dict_schema() -> None:
    with pytest.raises(InvalidResponseFormatError, match=_TOP):
        plan_structured_output(cast(BaseChatModel, _Fake()), "openai", _object(), binds_tools=False)


def test_the_plan_names_a_pydantic_class_by_its_class_name() -> None:
    class Reply(BaseModel):
        text: str

    assert plan_structured_output(cast(BaseChatModel, _Fake()), "openai", Reply, binds_tools=False).name == "Reply"
