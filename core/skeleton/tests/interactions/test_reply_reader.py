"""Oracles for ``read_reply_text`` — a person's typed reply read by the ask's own answer check.

A ``free`` ask's reply is the text where the ask carries a ``schema`` and the check admits the
text; else the JSON value it parses as, where the check admits that; else the text where the check
admits it. A reply admitted in neither reading is refused with each reading's reason, led by its
name, with no echo of the reply.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, QuestionFormat

from tai42_skeleton.interactions.answer_check import read_reply_text, schema_mismatch, schema_mismatch_reason

HEAD = "answer does not match schema: "

OBJECT_REQUIRING_A = {"type": "object", "required": ["a"]}
STRING_MAX_3 = {"type": "string", "maxLength": 3}
INTEGER_MIN_1 = {"type": "integer", "minimum": 1}
NUMBER = {"type": "number"}
_M = {"properties": {"a": {"title": "A", "type": "integer"}}, "required": ["a"], "title": "M", "type": "object"}
# pydantic's ``Optional[M]`` for ``class M(BaseModel): a: int``.
OPTIONAL_MODEL = {"$defs": {"M": _M}, "anyOf": [{"$ref": "#/$defs/M"}, {"type": "null"}]}
# pydantic's ``Optional[Literal[1, 2]]``.
OPTIONAL_LITERAL = {"anyOf": [{"enum": [1, 2], "type": "integer"}, {"type": "null"}]}
# pydantic's ``class N(BaseModel): m: Optional[M] = None``.
NESTED_OPTIONAL_MODEL = {
    "$defs": {"M": _M},
    "properties": {"m": {"anyOf": [{"$ref": "#/$defs/M"}, {"type": "null"}], "default": None}},
    "title": "N",
    "type": "object",
}


def _or_null(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


def _free(schema: dict[str, Any] | None = None) -> QuestionFormat:
    return QuestionFormat(
        answer_format=AnswerFormat.FREE, format_payload=None if schema is None else {"schema": schema}
    )


def _refusal(reply: str, schema: dict[str, Any]) -> AnswerMismatchError:
    with pytest.raises(AnswerMismatchError) as exc:
        read_reply_text(_free(schema), reply)
    return exc.value


# -- the reading ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "expected"),
    [('{"approve": true}', {"approve": True}), ("done for now", "done for now"), ("42", 42), ("null", None)],
)
def test_with_no_schema_the_reply_is_the_value_where_it_parses_else_the_text(reply, expected):
    assert read_reply_text(_free(), reply) == expected


@pytest.mark.parametrize("reply", ["NaN", "Infinity", "-Infinity", "1e999", "[-1e999]"])
def test_a_non_finite_number_is_no_json_value_and_reads_as_the_text(reply):
    assert read_reply_text(_free(), reply) == reply


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": ["string", "number"]},
        {"anyOf": [{"type": "string"}, {"type": "number"}]},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
    ],
)
def test_a_schema_that_takes_text_takes_the_reply_as_the_text(schema):
    assert read_reply_text(_free(schema), "42") == "42"
    assert read_reply_text(_free(schema), '"yes"') == '"yes"'


def test_a_string_or_null_schema_takes_null_as_the_text():
    assert read_reply_text(_free(_or_null({"type": "string"})), "null") == "null"


def test_a_schema_naming_no_type_takes_every_reply_as_the_text():
    assert read_reply_text(_free({"description": "anything"}), '{"a":1}') == '{"a":1}'


def test_a_number_schema_takes_the_reply_as_the_number():
    assert read_reply_text(_free(NUMBER), "42") == 42


def test_an_object_schema_takes_the_reply_as_the_object():
    assert read_reply_text(_free(OBJECT_REQUIRING_A), '{"a":1}') == {"a": 1}


def test_an_optional_object_takes_the_object_and_null_as_null():
    assert read_reply_text(_free(OPTIONAL_MODEL), '{"a":1}') == {"a": 1}
    assert read_reply_text(_free(OPTIONAL_MODEL), "null") is None


def test_a_text_ask_s_reply_is_the_text_as_given():
    question = QuestionFormat(answer_format=AnswerFormat.TEXT)
    assert read_reply_text(question, ' {"a": 1} ') == ' {"a": 1} '


@pytest.mark.parametrize(
    ("fmt", "payload", "refusal"),
    [
        (AnswerFormat.CONFIRM, None, "a confirm ask takes answer, not answer_text"),
        (AnswerFormat.SELECT, {"options": ["a"]}, "a select ask takes answer, not answer_text"),
        (AnswerFormat.FORM, {"schema": {"type": "object"}}, "a form ask takes answer, not answer_text"),
        (AnswerFormat.EXTERNAL, None, "an external ask takes answer, not answer_text"),
    ],
)
def test_a_reply_to_any_other_format_is_refused_naming_the_format(fmt, payload, refusal):
    with pytest.raises(AnswerMismatchError) as exc:
        read_reply_text(QuestionFormat(answer_format=fmt, format_payload=payload), "yes")
    assert str(exc.value) == refusal
    assert exc.value.field is None


def test_a_reply_that_is_no_string_is_refused_as_the_text_check_refuses_it():
    with pytest.raises(AnswerMismatchError) as exc:
        read_reply_text(_free(NUMBER), 42)
    assert str(exc.value) == "answer must be a string"


# -- the refusal ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "schema", "reasons"),
    [
        ("soon", NUMBER, "as text, the reply is not of type 'number'"),
        (
            '{"b":1}',
            OBJECT_REQUIRING_A,
            "as text, the reply is not of type 'object'; as a value, 'a' is a required property",
        ),
        (
            "12345",
            OBJECT_REQUIRING_A,
            "as text, the reply is not of type 'object'; as a value, the reply is not of type 'object'",
        ),
        (
            '{"b":1}',
            OPTIONAL_MODEL,
            "as text, the reply is not valid under any of the given schemas; as a value, 'a' is a required property",
        ),
        ("12345", STRING_MAX_3, "as text, the reply is too long; as a value, the reply is not of type 'string'"),
        (
            "12345",
            _or_null(STRING_MAX_3),
            "as text, the reply is too long; as a value, the reply is not valid under any of the given schemas",
        ),
        (
            "0",
            INTEGER_MIN_1,
            "as text, the reply is not of type 'integer'; as a value, the reply is less than the minimum of 1",
        ),
        (
            "0",
            _or_null(INTEGER_MIN_1),
            "as text, the reply is not valid under any of the given schemas; "
            "as a value, the reply is less than the minimum of 1",
        ),
        (
            "5",
            OPTIONAL_LITERAL,
            "as text, the reply is not valid under any of the given schemas; "
            "as a value, the reply is not one of [1, 2]",
        ),
        (
            '{"m": {"b": 1}}',
            NESTED_OPTIONAL_MODEL,
            "as text, the reply is not of type 'object'; as a value, at m: 'a' is a required property",
        ),
        (
            '{"m": 5}',
            NESTED_OPTIONAL_MODEL,
            "as text, the reply is not of type 'object'; "
            "as a value, at m: the reply is not valid under any of the given schemas",
        ),
        ('"42"', NUMBER, "as text, the reply is not of type 'number'; as a value, the reply is not of type 'number'"),
    ],
)
def test_a_reply_admitted_in_neither_reading_is_refused_with_each_reading_s_reason(reply, schema, reasons):
    refused = _refusal(reply, schema)
    assert str(refused) == HEAD + reasons
    assert refused.field is None


@pytest.mark.parametrize(
    ("reply", "schema", "short_twin"),
    [
        ("x" * 4000, NUMBER, "soon"),
        (json.dumps({"b": "x" * 3996}), OBJECT_REQUIRING_A, '{"b":1}'),
        (json.dumps({"b": "x" * 3996}), OPTIONAL_MODEL, '{"b":1}'),
        ("1" * 4000, STRING_MAX_3, "12345"),
        ("1" * 4000, _or_null(STRING_MAX_3), "12345"),
        ("0".rjust(4000), INTEGER_MIN_1, "0"),
        ("0".rjust(4000), _or_null(INTEGER_MIN_1), "0"),
        ("5".rjust(4000), OPTIONAL_LITERAL, "5"),
        ("1" * 4000, OBJECT_REQUIRING_A, "12345"),
        (json.dumps("4" * 3998), NUMBER, '"42"'),
        (json.dumps({"m": {"b": "x" * 3990}}), NESTED_OPTIONAL_MODEL, '{"m": {"b": 1}}'),
        (json.dumps({"m": "x" * 3996}), NESTED_OPTIONAL_MODEL, '{"m": 5}'),
    ],
    ids=lambda case: case if isinstance(case, str) and len(case) < 40 else "",
)
def test_a_reply_of_4000_characters_is_refused_with_its_short_twin_s_words(reply, schema, short_twin):
    assert len(reply) >= 4000
    refused = str(_refusal(reply, schema))
    assert refused == str(_refusal(short_twin, schema))
    assert "x" * 20 not in refused
    assert "1" * 20 not in refused


def test_the_part_at_a_named_field_is_replaced_by_the_noun():
    reply = json.dumps({"m": "x" * 3990})
    refused = str(_refusal(reply, NESTED_OPTIONAL_MODEL))
    assert refused.endswith("as a value, at m: the reply is not valid under any of the given schemas")


def test_a_key_judged_under_property_names_is_never_called_the_reply():
    schema = {"type": "object", "propertyNames": {"maxLength": 3}}
    refused = str(_refusal('{"abcdef": 1}', schema))
    assert refused == HEAD + "as text, the reply is not of type 'object'; as a value, 'abcdef' is too long"
    assert "the reply is too long" not in refused


@pytest.mark.parametrize(
    ("value", "schema", "reason"),
    [
        ({"k": 1, "z": "k"}, {"propertyNames": {"maxLength": 0}}, "'k' is expected to be empty"),
        ({"k": 1, "z": "k"}, {"propertyNames": False}, "False schema does not allow 'k'"),
        ({"k": "k"}, {"propertyNames": False}, "False schema does not allow 'k'"),
        ({"k": "k"}, {"propertyNames": {"anyOf": [False]}}, "False schema does not allow 'k'"),
        (
            {"a": {"k": "k"}},
            {"properties": {"a": {"propertyNames": {"maxLength": 0}}}},
            "at a: 'k' is expected to be empty",
        ),
    ],
)
def test_a_key_that_is_also_a_value_keeps_the_check_s_words_and_place(value, schema, reason):
    # Python shares one object for a one-character string: the key ``k`` is the value ``"k"`` too.
    assert schema_mismatch_reason(value, schema) == reason


_DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"


@pytest.mark.parametrize(
    "schema",
    [
        {
            "$schema": _DRAFT_2020_12,
            "propertyNames": {"enum": ["a"]},
            "additionalProperties": {"$ref": "#"},
        },
        {
            "properties": {"a": {"$ref": "#/$defs/keyed"}},
            "$defs": {"keyed": {"$schema": _DRAFT_2020_12, "propertyNames": {"enum": ["a"]}}},
        },
    ],
    ids=["root-reached-by-ref", "defs-entry"],
)
def test_a_key_under_a_subschema_naming_its_dialect_keeps_the_check_s_words_and_place(schema):
    assert schema_mismatch_reason({"a": {"k": "k"}}, schema) == "at a: 'k' is not one of ['a']"


def test_an_echo_is_replaced_only_as_a_whole_token():
    # ``const`` 30 refusing the value 3: the words open with ``30``, which is no echo of ``3``.
    refused = str(_refusal("3", {"const": 30}))
    assert refused == HEAD + "as text, 30 was expected; as a value, 30 was expected"


# -- the check's wording for a person over every keyword --------------------------------------------


@pytest.mark.parametrize(
    ("schema", "value", "reason"),
    [
        ({"type": "string"}, 1, "the reply is not of type 'string'"),
        ({"enum": [1, 2]}, 5, "the reply is not one of [1, 2]"),
        ({"minimum": 1}, 0, "the reply is less than the minimum of 1"),
        ({"maximum": 1}, 2, "the reply is greater than the maximum of 1"),
        ({"exclusiveMinimum": 1}, 1, "the reply is less than or equal to the minimum of 1"),
        ({"exclusiveMaximum": 1}, 1, "the reply is greater than or equal to the maximum of 1"),
        ({"multipleOf": 2}, 3, "the reply is not a multiple of 2"),
        ({"minLength": 3}, "ab", "the reply is too short"),
        ({"maxLength": 1}, "ab", "the reply is too long"),
        ({"minItems": 2}, [1], "the reply is too short"),
        ({"maxItems": 1}, [1, 2], "the reply is too long"),
        ({"uniqueItems": True}, [1, 1], "the reply has non-unique elements"),
        ({"pattern": "^a$"}, "b", "the reply does not match '^a$'"),
        ({"contains": {"type": "string"}}, [1], "the reply does not contain items matching the given schema"),
        ({"minProperties": 2}, {"a": 1}, "the reply does not have enough properties"),
        ({"maxProperties": 1}, {"a": 1, "b": 2}, "the reply has too many properties"),
        ({"anyOf": [{"type": "string"}, {"type": "null"}]}, 1, "the reply is not valid under any of the given schemas"),
        ({"oneOf": [{"type": "string"}, {"type": "null"}]}, 1, "the reply is not valid under any of the given schemas"),
        (
            {"oneOf": [{"type": "integer"}, {"minimum": 0}]},
            1,
            "the reply is valid under each of {'minimum': 0}, {'type': 'integer'}",
        ),
        ({"not": {"type": "integer"}}, 1, "the reply should not be valid under {'type': 'integer'}"),
        ({"format": "email"}, "x", "the reply is not a 'email'"),
        ({"required": ["a"]}, {}, "'a' is a required property"),
        ({"const": 3}, 4, "3 was expected"),
        ({"dependentRequired": {"a": ["b"]}}, {"a": 1}, "'b' is a dependency of 'a'"),
        (
            {"prefixItems": [{"type": "integer"}], "items": False},
            [1, "x", "y"],
            "Expected at most 1 item but found 2 extra: ['x', 'y']",
        ),
        ({"additionalProperties": False}, {"k": 1}, "Additional properties are not allowed ('k' was unexpected)"),
        ({"unevaluatedProperties": False}, {"k": 1}, "Unevaluated properties are not allowed ('k' was unexpected)"),
        (
            {"prefixItems": [{"type": "integer"}], "unevaluatedItems": False},
            [1, "x"],
            "Unevaluated items are not allowed ('x' was unexpected)",
        ),
    ],
)
def test_the_reply_takes_the_place_of_every_opening_echo_and_other_words_stand(schema, value, reason):
    assert schema_mismatch_reason(value, schema) == reason


def test_a_conforming_answer_has_no_reason():
    assert schema_mismatch_reason(3, NUMBER) is None


@pytest.mark.parametrize(
    ("schema", "value", "reason"),
    [
        ({"allOf": [False]}, "secret-token", "False schema does not allow the reply"),
        ({"properties": {"k": False}}, {"k": "secret-token"}, "at k: False schema does not allow the reply"),
        (
            {"$schema": "http://json-schema.org/draft-07/schema#", "contains": {"type": "string"}},
            [7],
            "None of the reply are valid under the given schema",
        ),
    ],
)
def test_an_echo_of_the_reply_past_the_words_opening_is_replaced_too(schema, value, reason):
    assert schema_mismatch_reason(value, schema) == reason


def test_a_false_schema_s_part_shared_with_another_names_no_field_and_no_echo():
    # ``1`` at ``a`` and at ``k`` is one object: the fault's place cannot be told, so no field is named.
    schema = {"properties": {"k": False}}
    assert schema_mismatch_reason({"a": 1, "k": 1}, schema) == "False schema does not allow the reply"


def test_a_bound_equal_to_the_reply_keeps_its_words():
    # ``exclusiveMinimum`` 1 refusing 1: the bound after the opening echo is the schema's, never the reply.
    assert schema_mismatch_reason(1, {"exclusiveMinimum": 1}) == "the reply is less than or equal to the minimum of 1"


def test_a_malformed_schema_s_words_stand_as_the_check_gives_them():
    refused = _refusal("abc", {"type": "strin"})
    assert str(refused) == HEAD + "as text, 'strin' is not valid under any of the given schemas"


def test_every_other_caller_keeps_the_check_s_words():
    assert schema_mismatch("12345", STRING_MAX_3) == ("answer does not match schema: '12345' is too long", None)
