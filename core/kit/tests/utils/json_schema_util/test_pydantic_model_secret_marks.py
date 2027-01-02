"""pydantic_model: a place a schema marks a secret is marked in the JSON schema of the built type."""

from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from tai42_kit.utils.data.json_schema_util import json_schema_to_pydantic_model as build
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema

_TEXT = {"type": "string"}
_WRITE_ONLY = {**_TEXT, "writeOnly": True}
_PASSWORD = {**_TEXT, "format": "password"}
_NUMBER = {"type": "integer"}


def _object(properties: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, **more}


def _derived(schema: dict[str, Any]) -> dict[str, Any]:
    return TypeAdapter(build(schema, "Input")).json_schema()


def _secret_at(schema: dict[str, Any], *steps: str | int) -> bool:
    reader = ArgumentSchema(schema)
    place = reader.arguments()
    for step in steps:
        place = reader.below(place, step)
    return place.secret


@pytest.mark.parametrize(
    ("place", "steps"),
    [
        pytest.param(_WRITE_ONLY, (), id="write-only"),
        pytest.param(_PASSWORD, (), id="password"),
        pytest.param({**_TEXT, "format": "date", "writeOnly": True}, (), id="beside-another-format"),
        pytest.param({"writeOnly": True}, (), id="untyped"),
        pytest.param({"enum": ["a", "b"], "writeOnly": True}, (), id="enum"),
        pytest.param({"type": ["string", "null"], "writeOnly": True}, (), id="type-list"),
        pytest.param({**_WRITE_ONLY, "default": "x"}, (), id="with-a-default"),
        pytest.param({**_WRITE_ONLY, "default": None}, (), id="with-a-refused-default"),
        pytest.param({"anyOf": [_WRITE_ONLY, {"type": "null"}]}, (), id="any-of-option"),
        pytest.param({"$ref": "#/$defs/Marked"}, (), id="referenced"),
        pytest.param({"$ref": "#/$defs/Plain", "writeOnly": True}, (), id="beside-a-reference"),
        pytest.param({"allOf": [{"$ref": "#/$defs/Marked"}]}, (), id="all-of-scalar"),
        pytest.param({"allOf": [{"$ref": "#/$defs/Marked%3Cstr%3E"}]}, (), id="all-of-percent-encoded"),
        pytest.param({"allOf": [_object({"b": _TEXT}), {"writeOnly": True}]}, (), id="all-of-beside-an-object"),
        pytest.param({"allOf": [_object({"b": _TEXT}, writeOnly=True)]}, (), id="all-of-marked-object"),
        pytest.param({"allOf": [_object({"b": _WRITE_ONLY})]}, ("b",), id="field-of-an-all-of-member"),
        pytest.param({"type": "object", "additionalProperties": _WRITE_ONLY}, ("k",), id="map-value"),
        pytest.param(_object({"b": _TEXT}, additionalProperties=_WRITE_ONLY), ("k",), id="undeclared-key"),
        pytest.param(
            {"type": "object", "patternProperties": {"^k": _WRITE_ONLY}}, ("k",), id="pattern-of-an-open-object"
        ),
        pytest.param(
            {"type": "object", "patternProperties": {"^k": _WRITE_ONLY}, "additionalProperties": False},
            ("k",),
            id="pattern-of-a-closed-object",
        ),
        pytest.param({"type": "array", "items": _PASSWORD}, (0,), id="item"),
        pytest.param({"type": "array", "prefixItems": [_NUMBER, _WRITE_ONLY]}, (1,), id="tuple-place"),
        pytest.param({"type": "array", "prefixItems": [_WRITE_ONLY], "items": _NUMBER}, (0,), id="place-before-items"),
    ],
)
@pytest.mark.parametrize("required", [True, False], ids=["required", "optional"])
def test_a_marked_place_is_marked_in_the_derived_schema(
    place: dict[str, Any], steps: tuple[str | int, ...], required: bool
) -> None:
    schema = _object(
        {"a": place, "plain": _TEXT},
        required=["a"] if required else [],
        **{"$defs": {"Marked": _WRITE_ONLY, "Marked<str>": _WRITE_ONLY, "Plain": _TEXT}},
    )
    derived = _derived(schema)
    assert _secret_at(schema, "a", *steps)
    assert _secret_at(derived, "a", *steps)
    assert not _secret_at(derived, "plain")


def test_a_recursive_object_keeps_the_mark_at_every_depth() -> None:
    node = _object({"key": _WRITE_ONLY, "next": {"anyOf": [{"$ref": "#/$defs/Node"}, {"type": "null"}]}})
    assert _secret_at(_derived({"$ref": "#/$defs/Node", "$defs": {"Node": node}}), "next", "next", "key")


def test_a_marked_field_keeps_its_title_description_and_constraints() -> None:
    field = {**_WRITE_ONLY, "title": "Token", "description": "the token", "minLength": 2, "format": "password"}
    model = build(_object({"token": field}, required=["token"]), "Input")
    assert model.model_json_schema()["properties"]["token"] == field
    with pytest.raises(ValidationError):
        model.model_validate({"token": "x"})
    assert model.model_validate({"token": "abc"}).model_dump() == {"token": "abc"}


def test_a_format_that_marks_no_secret_marks_none() -> None:
    derived = _derived(_object({"day": {**_TEXT, "format": "date"}, "tags": {"type": "array", "prefixItems": [_TEXT]}}))
    assert derived["properties"] == {
        "day": {"format": "date", "title": "Day", "type": "string"},
        "tags": {"items": {}, "title": "Tags", "type": "array"},
    }
