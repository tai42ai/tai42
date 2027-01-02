"""What a tool's input JSON schema says of a place in the arguments: a secret, text only, or nothing."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, SecretStr

from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema

_SECRET = {"type": "string", "writeOnly": True}
_TEXT = {"type": "string"}


@pytest.mark.parametrize("mark", [{"writeOnly": True}, {"format": "password"}])
def test_each_mark_alone_makes_a_place_a_secret(mark: dict[str, Any]) -> None:
    schema = ArgumentSchema({"properties": {"token": {"type": "string", **mark}, "label": _TEXT}})
    arguments = schema.arguments()

    assert schema.below(arguments, "token").secret
    assert not schema.below(arguments, "label").secret


def test_a_place_takes_text_only_anything_or_is_not_spoken_of() -> None:
    schema = ArgumentSchema({"type": "object", "properties": {"label": _TEXT, "blob": {}}})
    arguments = schema.arguments()

    assert schema.below(arguments, "label").text is True
    assert schema.below(arguments, "blob").text is False
    assert schema.below(arguments, "other").text is None


@pytest.mark.parametrize(
    "stated",
    [
        {"properties": {"key": _SECRET}},
        {"patternProperties": {"^k": _SECRET}},
        {"additionalProperties": _SECRET},
        {"items": _SECRET},
        {"items": [_TEXT, _SECRET]},
        {"prefixItems": [_TEXT, _SECRET]},
        {"anyOf": [{"type": "null"}, {"properties": {"key": _SECRET}}]},
        {"oneOf": [{"type": "null"}, _SECRET]},
        {"allOf": [{"minProperties": 1}, {"properties": {"key": _SECRET}}]},
        {"$ref": "#/$defs/Held"},
        {"properties": {"deeper": {"anyOf": [{"type": "null"}, {"items": {"$ref": "#/$defs/Held"}}]}}},
    ],
)
def test_a_mark_is_found_wherever_a_schema_can_state_it(stated: dict[str, Any]) -> None:
    schema = ArgumentSchema(
        {"properties": {"held": stated, "label": _TEXT}, "$defs": {"Held": {"properties": {"key": _SECRET}}}}
    )
    arguments = schema.arguments()

    assert schema.marks_a_secret(arguments)
    assert schema.marks_a_secret(schema.below(arguments, "held"))
    assert not schema.marks_a_secret(schema.below(arguments, "label"))


@pytest.mark.parametrize(
    "root",
    [
        {},
        True,
        None,
        {"properties": {"label": _TEXT}},
        {"properties": {"label": _TEXT}, "$defs": {"Unused": _SECRET}},
        {"properties": {"held": {"$ref": "#/$defs/Missing"}}},
    ],
)
def test_a_schema_that_reaches_no_mark_marks_nothing(root: Any) -> None:
    schema = ArgumentSchema(root)

    assert not schema.marks_a_secret(schema.arguments())


def _with_key(key: dict[str, Any], **more: Any) -> dict[str, Any]:
    """The schema of ``{"login": {"key": ...}}``, ``more`` beside the root's properties."""
    return {"type": "object", "properties": {"login": {"type": "object", "properties": {"key": key}}}, **more}


def _nested(ref: str) -> dict[str, Any]:
    """The same, with the definition of the key's schema inside ``login``."""
    schema = _with_key({"$ref": ref})
    schema["properties"]["login"]["$defs"] = {"Key": _SECRET}
    return schema


@pytest.mark.parametrize(
    "root",
    [
        pytest.param(_with_key({"$ref": "#/$defs/Key"}, **{"$defs": {"Key": _SECRET}}), id="root-definition"),
        pytest.param(_with_key({"$ref": "#/definitions/Key"}, definitions={"Key": _SECRET}), id="definitions"),
        pytest.param(
            _with_key({"$ref": "#/definitions/Key"}, **{"$defs": {"Key": _SECRET}}), id="definitions-kept-as-defs"
        ),
        pytest.param(
            _with_key({"$ref": "#/$defs/Key%3Cstr%3E"}, **{"$defs": {"Key<str>": _SECRET}}), id="percent-encoded"
        ),
        pytest.param(_with_key({"$ref": "#/$defs/a~1b"}, **{"$defs": {"a/b": _SECRET}}), id="escaped-slash"),
        pytest.param(_with_key({"$ref": "#/$defs/a%7E1b"}, **{"$defs": {"a/b": _SECRET}}), id="encoded-escape"),
        pytest.param(_nested("#/$defs/Key"), id="nested-by-a-root-pointer"),
        pytest.param(_nested("#/properties/login/$defs/Key"), id="nested-by-its-pointer"),
        pytest.param(_with_key({"$ref": "Key"}, **{"$defs": {"Key": {**_SECRET, "$id": "Key"}}}), id="bare-name"),
        pytest.param(
            _with_key(
                {"$ref": "https://acme.example/s#/$defs/Key"},
                **{"$id": "https://acme.example/s", "$defs": {"Key": _SECRET}},
            ),
            id="absolute",
        ),
        pytest.param(
            _with_key({"allOf": [{"$ref": "#/$defs/Key%3Cstr%3E"}]}, **{"$defs": {"Key<str>": _SECRET}}),
            id="all-of-percent-encoded",
        ),
    ],
)
def test_a_mark_is_read_through_every_form_of_reference(root: dict[str, Any]) -> None:
    schema = ArgumentSchema(root)
    key = schema.below(schema.below(schema.arguments(), "login"), "key")

    assert key.secret
    assert schema.marks_a_secret(schema.arguments())


def test_a_reference_by_the_root_s_title_reads_the_root() -> None:
    child = {"anyOf": [{"$ref": "#/$defs/Loop"}, {"type": "null"}]}
    schema = ArgumentSchema({"title": "Loop", "properties": {"child": child, "key": _SECRET}})
    below = schema.below(schema.below(schema.arguments(), "child"), "child")

    assert schema.below(below, "key").secret


@pytest.mark.parametrize(
    "root",
    [
        pytest.param(_with_key({"$ref": "#Key"}, **{"$defs": {"Held": {**_SECRET, "$anchor": "Key"}}}), id="anchor"),
        pytest.param(_with_key({"$ref": "#/$defs/Key"}, **{"$defs": {"Key": {"$ref": "#/$defs/Key"}}}), id="cycle"),
        pytest.param(_with_key({"$ref": "#/$defs/Other"}, **{"$defs": {"Key": _SECRET}}), id="nothing"),
        pytest.param(_with_key({"$ref": 7}, **{"$defs": {"Key": _SECRET}}), id="no-text"),
    ],
)
def test_a_reference_that_names_no_schema_says_nothing(root: dict[str, Any]) -> None:
    schema = ArgumentSchema(root)

    assert not schema.below(schema.below(schema.arguments(), "login"), "key").secret
    assert not schema.marks_a_secret(schema.arguments())


@pytest.mark.parametrize(("leaf", "marked"), [(_TEXT, False), (_SECRET, True)])
def test_a_schema_that_names_itself_is_read_to_its_end(leaf: dict[str, Any], marked: bool) -> None:
    node = {"properties": {"child": {"$ref": "#/$defs/Node"}, "leaf": leaf}}
    schema = ArgumentSchema({"properties": {"node": {"$ref": "#/$defs/Node"}}, "$defs": {"Node": node}})

    assert schema.marks_a_secret(schema.arguments()) is marked


def test_the_schema_of_a_model_with_a_secret_field_marks_it() -> None:
    class Credential(BaseModel):
        client_id: str
        client_secret: SecretStr | None = None

    schema = ArgumentSchema(Credential.model_json_schema())
    arguments = schema.arguments()

    assert schema.below(arguments, "client_secret").secret
    assert not schema.below(arguments, "client_id").secret
