"""The ``_trace`` injection: which subschemas of a fragment it widens and which it leaves untouched."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tai42_kit.states.templates.trace import as_declared, inject_trace
from tai42_kit.utils.data.json_schema_util import schema_validator


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": ["string", "null"]},
        {"enum": [1, 2]},
        {"type": "array", "items": {"type": "integer"}},
    ],
)
def test_inject_trace_leaves_schemas_that_validate_no_object_untouched(schema: dict) -> None:
    assert inject_trace(schema) == schema


def test_inject_trace_widens_an_object_type_list_and_an_untyped_property_constraint() -> None:
    widened = inject_trace(
        {"type": ["object", "null"], "properties": {"inner": {"additionalProperties": False}}},
    )
    assert "_trace" in widened["properties"]
    assert "_trace" in widened["properties"]["inner"]["properties"]
    assert "_trace" not in widened["properties"]["_trace"]["properties"]


_STAMP = {"at": "2026-01-01T00:00:00Z", "meta": None}


def _fits(schema: dict, value: Any) -> bool:
    return schema_validator(inject_trace(schema)).is_valid(value)


@pytest.mark.parametrize("pattern", ["^[a-z_]+$", "(?i)^[A-Z_]+$", "_", "."])
def test_a_key_pattern_never_judges_the_stamp(pattern: str) -> None:
    schema = {"type": "object", "patternProperties": {pattern: {"type": "integer"}}, "additionalProperties": False}
    assert _fits(schema, {"x_y": 1, "_trace": _STAMP})
    assert not _fits(schema, {"x_y": "s", "_trace": _STAMP})
    assert not _fits(schema, {"x_trace": "s"})


# What a person writes as a key pattern, Python's syntax across: flags, comments, groups, anchors, references.
_PATTERNS = [
    r"^[a-z_]+$",
    r"^[a-z0-9_-]+$",
    r"^.+$",
    r".*",
    r"",
    r"^\w+$",
    r"^[^.]+$",
    r"_",
    r"trace",
    r"^(a|_).*$",
    r"^x|_t",
    r"(?i)^[A-Z_]+$",
    r"(?is)^[a-z_]+$",
    r"(?m)^\w+$",
    r"(?a)^\w+$",
    r"(?u)^\w+$",
    r"(?i)(?s)^[a-z_]+$",
    r"(?i)(?m)(?s)^\w+$",
    r"(?x)(?i)^\w+$",
    "(?x) (?i)^\\w+$",
    r"(?x)^\w+$  # any word",
    "(?x)\n^\\w+$ # any word\n",
    "(?x)^\\w+$ # note\n",
    r"(?x)^\w+$",
    r"(?x)^\w+\ ?$",
    r"(?x)",
    r"(?x)# any key",
    r"(?x)  # any key",
    r"^\w+$(?#note)",
    r"(?#note)^\w+$",
    r"(?#note)(?i)^\w+$",
    "(?x)# c\n(?i)^\\w+$",
    r"(?i:^\w+$)",
    r"(?-i:^\w+$)",
    r"(?i)(?-i:^\w+$)",
    r"^(\w)(?:.*\1)?",
    r"^(?P<h>\w).*$",
    r"^(?!x-).*$",
    r"^(?!_).*$",
    r"(?<!y)_trace",
    r"(?<=_)t",
    r"\A\w+\Z",
    r"\b\w+\b",
    r"\w+\\",
    r"^[\w#]+$",
    r"(?x)^[\w#]+$",
    r"(?i)\w#",
    r"^\w{1,64}$",
    r"^(\w)\w*(?(1)e|x)$",
]
_KEYS = [
    "",
    "a",
    "ab",
    "A",
    "A_B",
    "trace",
    "my_trace",
    "_trace2",
    "_Trace",
    "_TRACE",
    "a.b",
    "x-y",
    "x-",
    "é",
    "a\nb",
    "_trace\n",
    "\n_t",
    "y_trace",
    "a#",
    "1",
    "aa",
    "tre",
    "_e",
    "\\",
    "a\\",
    "with space",
]


@pytest.mark.parametrize("pattern", _PATTERNS)
def test_a_key_pattern_past_the_stamp_judges_every_other_key_as_written(pattern: str) -> None:
    schema = {"type": "object", "patternProperties": {pattern: {}}}
    roomy = inject_trace(schema)
    (past,) = roomy["patternProperties"]
    assert re.search(past, "_trace") is None
    assert [key for key in _KEYS if bool(re.search(pattern, key)) != bool(re.search(past, key))] == []
    assert as_declared(roomy) == schema
    assert (past == pattern) == (re.search(pattern, "_trace") is None)


def test_a_key_pattern_the_stamp_does_not_match_is_kept_as_written() -> None:
    assert list(inject_trace({"patternProperties": {"^[a-z]+$": {}}})["patternProperties"]) == ["^[a-z]+$"]


def test_a_reference_into_a_key_pattern_still_reaches_its_schema() -> None:
    schema = {
        "type": "object",
        "patternProperties": {"^[a-z_/]+$": {"type": "integer"}},
        "properties": {"N": {"$ref": "#/patternProperties/%5E%5Ba-z_~1%5D+$"}},
    }
    assert _fits(schema, {"N": 1})
    assert not _fits(schema, {"N": "s"})


@pytest.mark.parametrize("typed", [{"type": "object"}, {}])
def test_the_stamp_never_counts_toward_the_fewest_properties(typed: dict) -> None:
    schema = {**typed, "minProperties": 1}
    assert not _fits(schema, {})
    assert not _fits(schema, {"_trace": _STAMP})
    assert _fits(schema, {"x": 1})
    assert _fits(schema, {"x": 1, "_trace": _STAMP})


@pytest.mark.parametrize("typed", [{"type": ["object", "null"]}, {}])
def test_the_stamp_never_counts_toward_the_most_properties_and_an_unstamped_object_has_no_room_more(
    typed: dict,
) -> None:
    schema = {**typed, "maxProperties": 1, "allOf": [{"not": {"type": "object", "required": ["z"]}}]}
    assert _fits(schema, {"x": 1})
    assert _fits(schema, {"x": 1, "_trace": _STAMP})
    assert not _fits(schema, {"x": 1, "y": 2})
    assert not _fits(schema, {"x": 1, "y": 2, "_trace": _STAMP})
    assert not _fits(schema, {"z": 1})
    assert _fits(schema, None)


def test_an_object_with_too_many_properties_is_told_so_once() -> None:
    validator = schema_validator(inject_trace({"type": "object", "maxProperties": 1}))
    errors = [error.message for error in validator.iter_errors({"x": 1, "y": 2, "z": 3})]
    assert errors == ["{'x': 1, 'y': 2, 'z': 3} has too many properties"]


_DECLARED = {
    "type": "object",
    "properties": {
        "a": {"$ref": "#/$defs/P"},
        "b": {"$ref": "#/patternProperties/%5E%5Ba-z_%5D%2B%24/$defs/Q"},
        "bounded": {"type": "object", "maxProperties": 2, "allOf": [{"required": ["x"]}]},
        "fewest": {"type": "object", "minProperties": 1, "dependentSchemas": {"x": {"required": ["y"]}}},
    },
    "patternProperties": {
        "^[a-z_]+$": {"type": ["object", "string"], "$defs": {"Q": {"type": "object"}}},
        "(?i)^[A-Z_]+$": {"type": "object", "maxProperties": 4, "minProperties": 2},
        "^k": True,
    },
    "propertyNames": {"pattern": "^[a-z]+$"},
    "additionalProperties": False,
    "$defs": {"P": {"type": "object", "additionalProperties": False}},
}


def test_a_schema_is_read_as_declared_once_the_room_for_the_stamp_is_taken_out() -> None:
    roomy = inject_trace(_DECLARED)
    assert roomy != _DECLARED
    assert roomy["properties"]["b"] != _DECLARED["properties"]["b"]
    assert as_declared(roomy) == _DECLARED
    assert as_declared(_DECLARED) == _DECLARED


def test_an_empty_map_of_dependent_schemas_the_stamp_did_not_touch_is_given_back() -> None:
    schema = {"type": "object", "dependentSchemas": {}, "additionalProperties": False}
    assert as_declared(inject_trace(schema)) == schema


def test_a_reference_that_passes_no_renamed_key_keeps_its_text() -> None:
    assert inject_trace(_DECLARED)["properties"]["a"] == {"$ref": "#/$defs/P"}


def test_a_reference_whose_separators_are_percent_encoded_follows_a_renamed_key() -> None:
    schema = {
        "type": "object",
        "patternProperties": {"^[a-z_]+$": {"type": "integer"}},
        "properties": {"N": {"$ref": "#/patternProperties%2F%5E%5Ba-z_%5D%2B%24"}},
    }
    assert _fits(schema, {"N": 1})
    assert not _fits(schema, {"N": "s"})
    assert as_declared(inject_trace(schema)) == schema
