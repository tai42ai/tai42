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


@pytest.mark.parametrize("title", [None, "", "   ", 7])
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


_MISSING = "response_format: Reference '#/$defs/Missing' not found."
_EXTERNAL = "response_format: ref paths are expected to be URI fragments, meaning they should start with #."


@pytest.mark.parametrize(
    ("schema", "message", "cause"),
    [
        ({"$ref": "#/$defs/Missing", "$defs": {}}, _MISSING, KeyError),
        (_object("T", x={"$ref": "#/$defs/Missing"}) | {"$defs": {}}, _MISSING, KeyError),
        ({"$ref": "https://example.test/schema"}, _EXTERNAL, ValueError),
        (_object("T", x={"$ref": "https://example.test/schema"}), _EXTERNAL, ValueError),
    ],
    ids=["missing at the root", "missing under properties", "external at the root", "external under properties"],
)
def test_a_ref_the_resolver_cannot_follow_is_refused_with_the_resolvers_message(
    schema: dict[str, Any], message: str, cause: type[Exception]
) -> None:
    with pytest.raises(InvalidResponseFormatError) as raised:
        resolved_response_format(schema)

    assert raised.value.args == (message,)
    assert type(raised.value.__cause__) is cause


def test_the_resolved_shape_inlines_every_ref_and_leaves_the_authored_dict_as_it_is() -> None:
    schema = {"title": "T", "type": "object", "properties": {"x": {"$ref": "#/$defs/X"}}, "$defs": {"X": _object("X")}}

    resolved = resolved_response_format(schema)

    assert resolved["properties"]["x"] == _object("X")
    assert schema["properties"]["x"] == {"$ref": "#/$defs/X"}


def test_a_root_ref_that_comes_back_round_is_refused_as_untitled() -> None:
    schema = {"$ref": "#/$defs/A", "$defs": {"A": {"$ref": "#/$defs/A"}}}
    with pytest.raises(InvalidResponseFormatError, match=_TOP):
        _title(schema)


def test_every_one_of_variant_titled_passes() -> None:
    schema = {"title": "Pick", "oneOf": [_object("A"), _object("B")]}
    assert _title(schema) == "Pick"


@pytest.mark.parametrize("variant", [_object(), _object(""), "not a schema"])
def test_an_untitled_one_of_variant_is_refused_by_its_place(variant: Any) -> None:
    schema = {"title": "Pick", "oneOf": [_object("A"), variant]}
    with pytest.raises(InvalidResponseFormatError, match=r"^response_format oneOf variant 1 needs a non-empty title$"):
        _title(schema)


def test_a_nested_one_of_counts_its_leaves() -> None:
    schema = {"title": "Pick", "oneOf": [_object("A"), {"title": "Group", "oneOf": [_object("B"), _object()]}]}
    with pytest.raises(InvalidResponseFormatError, match=r"^response_format oneOf variant 2 needs a non-empty title$"):
        _title(schema)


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


@pytest.mark.parametrize(
    "schema",
    [
        {"title": "Pick", "oneOf": [{"$ref": "#"}]},
        {"title": "P", "oneOf": [{"$ref": "#/$defs/U"}], "$defs": {"U": {"oneOf": [{"$ref": "#/$defs/U"}]}}},
    ],
    ids=["root", "defs"],
)
def test_a_one_of_that_refers_back_into_itself_is_refused_as_untitled(schema: dict[str, Any]) -> None:
    with pytest.raises(InvalidResponseFormatError, match=r"^response_format oneOf variant 0 needs a non-empty title$"):
        _title(schema)


class _Fake:
    def __init__(self) -> None:
        self.profile: dict[str, Any] = {}
        self.model_name = "fake-model"


def test_the_plan_refuses_an_untitled_dict_schema() -> None:
    with pytest.raises(InvalidResponseFormatError, match=_TOP):
        plan_structured_output(cast(BaseChatModel, _Fake()), "openai", _object())


def test_the_plan_names_a_pydantic_class_by_its_class_name() -> None:
    class Reply(BaseModel):
        text: str

    assert plan_structured_output(cast(BaseChatModel, _Fake()), "openai", Reply).name == "Reply"
