"""A call's arguments as a record holds them: what the tool's schema marks a secret is wrapped, the rest as given."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest
from fastmcp.tools import Tool
from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretText, SecretValue, mask_secrets

from tai42_kit.monitoring.encode import encode_payload
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema
from tai42_kit.utils.data.recorded_arguments import (
    recorded_arguments,
    recorded_arguments_text,
    recorded_tool_arguments,
)

_TEXT = {"type": "string"}
_SECRET = {"type": "string", "format": "password", "writeOnly": True}
_OPTIONAL_SECRETS = {"anyOf": [{"type": "object", "additionalProperties": _SECRET}, {"type": "null"}]}
_MARKING = {
    "type": "object",
    "properties": {
        "name": _TEXT,
        "value": _SECRET,
        "env": _OPTIONAL_SECRETS,
        "accounts": {"type": "array", "items": {"$ref": "#/$defs/Account"}},
        "options": {"type": "object", "additionalProperties": True},
    },
    "$defs": {"Account": {"type": "object", "properties": {"user": _TEXT, "key": _SECRET}}},
}
_PLAIN = {"type": "object", "properties": {"name": _TEXT, "options": {"type": "object"}}}


def _masked(arguments: Any) -> Any:
    return mask_secrets(recorded_arguments(arguments, ArgumentSchema(_MARKING)))


def test_a_marked_value_is_wrapped_and_the_others_stay_as_given() -> None:
    recorded = recorded_arguments({"name": "a", "value": "s3cr3t"}, ArgumentSchema(_MARKING))

    assert recorded["name"] == "a"
    assert isinstance(recorded["value"], SecretValue)
    assert recorded["value"].reveal() == "s3cr3t"


def test_marked_values_are_wrapped_at_any_depth_and_their_keys_stay() -> None:
    arguments = {
        "env": {"A": "s3cr3t", "B": "t0k3n"},
        "accounts": [{"user": "alice", "key": "s3cr3t"}, {"user": "bob", "key": "t0k3n"}],
        "options": {"anything": ["goes"]},
    }

    assert _masked(arguments) == {
        "env": {"A": SECRET_PLACEHOLDER, "B": SECRET_PLACEHOLDER},
        "accounts": [{"user": "alice", "key": SECRET_PLACEHOLDER}, {"user": "bob", "key": SECRET_PLACEHOLDER}],
        "options": {"anything": ["goes"]},
    }


def test_none_and_a_wrapped_value_stay_as_they_are() -> None:
    given = SecretValue("s3cr3t")
    recorded = recorded_arguments({"name": given, "value": given, "env": None}, ArgumentSchema(_MARKING))

    assert recorded["name"] is given
    assert recorded["value"] is given
    assert recorded["env"] is None


@pytest.mark.parametrize(
    ("arguments", "recorded"),
    [
        ({"env": "A=s3cr3t"}, {"env": SECRET_PLACEHOLDER}),
        ({"env": ["s3cr3t"]}, {"env": [SECRET_PLACEHOLDER]}),
        ({"accounts": {"key": "s3cr3t"}}, {"accounts": {"key": SECRET_PLACEHOLDER}}),
        ({"name": "a", "vale": "s3cr3t"}, {"name": "a", "vale": SECRET_PLACEHOLDER}),
        ("s3cr3t", SECRET_PLACEHOLDER),
    ],
    ids=["text-for-an-object", "list-for-an-object", "object-for-a-list", "undeclared", "text-for-the-arguments"],
)
def test_a_value_with_no_place_in_a_marking_schema_is_wrapped(arguments: Any, recorded: Any) -> None:
    assert _masked(arguments) == recorded


@pytest.mark.parametrize("schema", [_PLAIN, {}, True])
def test_a_schema_that_marks_nothing_answers_the_arguments_themselves(schema: Any) -> None:
    arguments = {"name": "a", "undeclared": ["b"]}

    assert recorded_arguments(arguments, ArgumentSchema(schema)) is arguments


def test_the_arguments_are_never_mutated() -> None:
    arguments = {"value": "s3cr3t", "accounts": [{"key": "s3cr3t"}]}
    given = deepcopy(arguments)

    recorded_arguments(arguments, ArgumentSchema(_MARKING))

    assert arguments == given


def test_the_monitoring_encoding_writes_the_placeholder() -> None:
    recorded = recorded_arguments({"name": "a", "value": "s3cr3t"}, ArgumentSchema(_MARKING))

    encoded = str(encode_payload(recorded))
    assert SECRET_PLACEHOLDER in encoded
    assert "s3cr3t" not in encoded


def test_a_text_of_arguments_is_written_again_with_the_placeholder() -> None:
    text = recorded_arguments_text('{"name": "a", "value": "s3cr3t", "env": null}', ArgumentSchema(_MARKING))

    assert json.loads(text) == {"name": "a", "value": SECRET_PLACEHOLDER, "env": None}


@pytest.mark.parametrize("text", ['{"name": "a", "value": "s3cr', "value=s3cr3t", ""])
def test_a_text_that_is_no_json_is_the_placeholder_whole(text: str) -> None:
    assert recorded_arguments_text(text, ArgumentSchema(_MARKING)) == SECRET_PLACEHOLDER


@pytest.mark.parametrize("text", ['{"name":  "a"}', '{"name": "a', ""])
def test_a_text_under_a_schema_that_marks_nothing_stays_as_given(text: str) -> None:
    assert recorded_arguments_text(text, ArgumentSchema(_PLAIN)) == text


def test_a_tools_arguments_are_read_by_its_input_schema() -> None:
    def keep(name: str, value: SecretText) -> None: ...

    recorded = recorded_tool_arguments({"name": "a", "value": "s3cr3t"}, Tool.from_function(keep))

    assert mask_secrets(recorded) == {"name": "a", "value": SECRET_PLACEHOLDER}


def test_the_arguments_of_no_tool_stay_as_given() -> None:
    arguments = {"value": "s3cr3t"}

    assert recorded_tool_arguments(arguments, None) is arguments
