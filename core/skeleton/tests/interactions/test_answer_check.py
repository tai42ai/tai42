"""Oracles for the shared ``check_answer`` — the one answer check every interactions door reaches.

Each format's rule, the field-located schema mismatch, and FREE/EXTERNAL's schema-only behavior
are pinned directly against :func:`tai42_skeleton.interactions.answer_check.check_answer`, the
callable behind the ``tai42_app.interactions.check_answer`` facet.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.interactions import (
    AnswerFormat,
    AnswerMismatchError,
    InteractionRequest,
    QuestionFormat,
)

from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.interactions import callback_claim
from tai42_skeleton.interactions.answer_check import check_answer, schema_mismatch
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.routers import interactions as router

from .._fakes.caller_identity import deployment_caller
from .._http_requests import http_request
from .._http_responses import response_json
from .._interactions_store import configure_interactions_store


def _qf(fmt: AnswerFormat, payload: dict | None = None) -> QuestionFormat:
    return QuestionFormat(answer_format=fmt, format_payload=payload)


def test_text_requires_a_string():
    check_answer(_qf(AnswerFormat.TEXT), "hello")
    with pytest.raises(AnswerMismatchError, match="must be a string"):
        check_answer(_qf(AnswerFormat.TEXT), 5)


def test_confirm_requires_a_boolean():
    check_answer(_qf(AnswerFormat.CONFIRM), True)
    with pytest.raises(AnswerMismatchError, match="must be a boolean"):
        check_answer(_qf(AnswerFormat.CONFIRM), "yes")


def test_select_must_be_an_offered_option():
    qf = _qf(AnswerFormat.SELECT, {"options": ["a", "b"]})
    check_answer(qf, "a")
    with pytest.raises(AnswerMismatchError, match="must be one of"):
        check_answer(qf, "z")


def test_form_must_conform_and_names_the_failing_field():
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
    qf = _qf(AnswerFormat.FORM, {"schema": schema})
    check_answer(qf, {"count": 3})
    with pytest.raises(AnswerMismatchError, match=r"^Enter a whole number$") as exc:
        check_answer(qf, {"count": "abc"})
    assert exc.value.field == "count"


def test_form_rejects_a_non_object_and_a_missing_schema():
    with pytest.raises(AnswerMismatchError, match="must be an object"):
        check_answer(_qf(AnswerFormat.FORM, {"schema": {"type": "object"}}), "not-a-dict")
    with pytest.raises(AnswerMismatchError, match="schema is invalid"):
        check_answer(_qf(AnswerFormat.FORM, {}), {"x": 1})


@pytest.mark.parametrize(
    ("fmt", "good", "bad"),
    [
        ("date", "2024-01-15", "2024-02-30"),
        ("time", "09:30", "24:00"),
        ("date-time", "2024-01-15T10:30:00Z", "2024-01-15T10:30:00"),
    ],
)
def test_form_asserts_the_string_formats_on_the_answer(fmt, good, bad):
    schema = {"type": "object", "properties": {"when": {"type": "string", "format": fmt}}}
    qf = _qf(AnswerFormat.FORM, {"schema": schema})
    check_answer(qf, {"when": good})
    with pytest.raises(AnswerMismatchError, match=r"^Enter a (date|time)") as exc:
        check_answer(qf, {"when": bad})
    assert exc.value.field == "when"


def test_form_date_time_rejects_a_missing_offset_and_a_bad_time():
    # An RFC 3339 date-time needs a Z/offset; a time out of range fails its own format.
    dt = _qf(
        AnswerFormat.FORM,
        {"schema": {"type": "object", "properties": {"at": {"type": "string", "format": "date-time"}}}},
    )
    check_answer(dt, {"at": "2024-01-15T10:30:00+01:00"})
    with pytest.raises(AnswerMismatchError, match=r"^Enter a date and time with its time zone$"):
        check_answer(dt, {"at": "2024-01-15T10:30:00"})  # no offset
    tm = _qf(
        AnswerFormat.FORM, {"schema": {"type": "object", "properties": {"t": {"type": "string", "format": "time"}}}}
    )
    check_answer(tm, {"t": "09:30:00"})
    with pytest.raises(AnswerMismatchError, match=r"^Enter a time as HH:MM$"):
        check_answer(tm, {"t": "24:00"})


@pytest.mark.parametrize(
    ("fmt", "bad"),
    [
        # Regex-matching values whose calendar/wall-clock is invalid, so the shape passes
        # but the stdlib parse rejects them: the format checker returns False either way.
        ("time", "9:3"),  # single-digit minute: fails the HH:MM regex
        ("date-time", "2024-02-30T10:30:00Z"),  # shape ok, calendar impossible
    ],
)
def test_form_format_rejects_shape_ok_but_invalid_value(fmt, bad):
    qf = _qf(AnswerFormat.FORM, {"schema": {"type": "object", "properties": {"v": {"type": "string", "format": fmt}}}})
    with pytest.raises(AnswerMismatchError, match=r"^Enter a") as exc:
        check_answer(qf, {"v": bad})
    assert exc.value.field == "v"


@pytest.mark.parametrize("fmt", ["date", "time", "date-time"])
def test_form_format_leaves_a_non_string_to_the_type_check(fmt):
    # A format checker only judges strings; a non-string value is a plain type mismatch,
    # never a format complaint, so the checker passes it through to the ``type`` keyword.
    qf = _qf(AnswerFormat.FORM, {"schema": {"type": "object", "properties": {"v": {"type": "string", "format": fmt}}}})
    with pytest.raises(AnswerMismatchError, match=r"^Enter text$"):
        check_answer(qf, {"v": 5})


def test_form_refuses_a_malformed_email_with_the_plain_sentence():
    schema = {"type": "object", "properties": {"email": {"type": "string", "format": "email"}}}
    qf = _qf(AnswerFormat.FORM, {"schema": schema})
    check_answer(qf, {"email": "alice@example.org"})
    with pytest.raises(AnswerMismatchError, match=r"^Enter a valid email address$") as exc:
        check_answer(qf, {"email": "dhdhdh"})
    assert exc.value.field == "email"


@pytest.mark.parametrize("empty", ["", [], ["", " "]])
def test_form_refuses_a_required_field_left_empty_as_not_answered(empty):
    prop = {"type": "string"} if empty == "" else {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"v": prop}, "required": ["v"]}
    with pytest.raises(AnswerMismatchError) as exc:
        check_answer(_qf(AnswerFormat.FORM, {"schema": schema}), {"v": empty})
    assert (str(exc.value), exc.value.field) == (built_in_text("field_required"), "v")


_LINES = {"type": "array", "items": {"type": "string"}}


@pytest.mark.parametrize(
    "prop",
    [
        {"$ref": "#/$defs/lines"},
        {"$ref": "#/$defs/again"},
        {"$ref": "#named"},
        {"type": "array", "items": {"$ref": "#/$defs/line"}},
        {"type": ["array", "null"], "items": {"type": ["string", "null"]}},
        {"anyOf": [{"$ref": "#/$defs/lines"}, {"type": "null"}]},
        {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        {"allOf": [{"$ref": "#/$defs/lines"}]},
    ],
)
def test_form_reads_a_typed_list_however_its_schema_is_written(prop):
    definitions = {
        "line": {"type": "string"},
        "lines": _LINES,
        "again": {"$ref": "#/$defs/lines"},
        "other": {"$anchor": "named", **_LINES},
    }
    schema = {"type": "object", "properties": {"v": prop}, "$defs": definitions, "required": ["v"]}
    question = _qf(AnswerFormat.FORM, {"schema": schema})
    assert check_answer(question, {"v": ["", "Ann ", " ", "Bo"]}) == {"v": ["", "Ann ", " ", "Bo"]}
    with pytest.raises(AnswerMismatchError, match="This field is required"):
        check_answer(question, {"v": ["", " "]})


@pytest.mark.parametrize("items", [{"$ref": "#/$defs/pick"}, {"anyOf": [{"$ref": "#/$defs/pick"}, {"type": "null"}]}])
def test_form_keeps_a_blank_pick_of_a_choice_list_it_refers_to(items):
    schema = {
        "type": "object",
        "properties": {"v": {"type": "array", "items": items}},
        "$defs": {"pick": {"type": "string", "enum": [" ", "a"]}},
        "required": ["v"],
    }
    assert check_answer(_qf(AnswerFormat.FORM, {"schema": schema}), {"v": [" "]}) == {"v": [" "]}


_ADDRESS = {
    "type": "object",
    "properties": {"mail": {"type": "string", "format": "email"}, "lines": _LINES, "street": {"type": "string"}},
    "required": ["street"],
}


@pytest.mark.parametrize(
    "prop", [_ADDRESS, {"$ref": "#/$defs/a"}, {"anyOf": [{"$ref": "#/$defs/a"}, {"type": "null"}]}]
)
def test_form_refuses_a_required_field_left_empty_inside_a_filled_object(prop):
    schema = {"type": "object", "properties": {"home": prop}, "$defs": {"a": _ADDRESS}}
    question = _qf(AnswerFormat.FORM, {"schema": schema})
    with pytest.raises(AnswerMismatchError):
        check_answer(question, {"home": {"street": "", "mail": "a@b.co"}})
    # A required object is demanded whole: its own required fields say what is missing.
    with pytest.raises(AnswerMismatchError):
        check_answer(_qf(AnswerFormat.FORM, {"schema": {**schema, "required": ["home"]}}), {"home": {"street": ""}})


def test_form_refuses_a_required_field_left_empty_inside_a_list_of_objects():
    schema = {"type": "object", "properties": {"homes": {"type": "array", "items": _ADDRESS}}}
    with pytest.raises(AnswerMismatchError):
        check_answer(_qf(AnswerFormat.FORM, {"schema": schema}), {"homes": [{"street": "", "lines": ["x"]}]})


def test_form_leaves_an_object_of_no_declared_fields_as_written():
    schema = {"type": "object", "properties": {"any": {"type": "object"}}}
    answer = {"any": {"a": "", "b": []}}
    assert check_answer(_qf(AnswerFormat.FORM, {"schema": schema}), answer) == answer


def test_form_refuses_a_schema_whose_reference_names_nothing():
    schema = {"type": "object", "properties": {"v": {"$ref": "#/$defs/none"}}}
    with pytest.raises(AnswerMismatchError, match="schema is invalid"):
        check_answer(_qf(AnswerFormat.FORM, {"schema": schema}), {"v": [""]})


def test_form_refuses_an_answer_nested_too_deep_to_check():
    schema = {"type": "object", "properties": {"v": {"$ref": "#/$defs/tree"}}}
    schema["$defs"] = {"tree": {"type": "array", "items": {"$ref": "#/$defs/tree"}}}
    deep: list = []
    for _ in range(5000):
        deep = [deep]
    with pytest.raises(AnswerMismatchError, match="nests too deeply"):
        check_answer(_qf(AnswerFormat.FORM, {"schema": schema}), {"v": deep})


def test_form_refuses_a_broken_pattern_and_a_date_bound_with_their_sentences():
    schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "pattern": "^[0-9]{4}$"},
            "on": {"type": "string", "format": "date", "minDate": "2026-01-01"},
        },
    }
    qf = _qf(AnswerFormat.FORM, {"schema": schema})
    with pytest.raises(AnswerMismatchError, match=r"^This value is not in the expected form$") as exc:
        check_answer(qf, {"code": "12a4"})
    assert exc.value.field == "code"
    with pytest.raises(AnswerMismatchError, match=r"^Choose a date on or after 2026-01-01$") as exc:
        check_answer(qf, {"on": "2025-12-31"})
    assert exc.value.field == "on"


def test_form_drops_a_field_whose_controlling_field_is_hidden():
    # ``c`` shows when ``b`` is filled; ``b`` is hidden by ``a``, and hides ``c`` with it.
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "string"},
            "b": {"type": "string", "visibleWhen": {"field": "a", "equals": "yes"}},
            "c": {"type": "integer", "minimum": 5, "visibleWhen": {"field": "b", "notEmpty": True}},
        },
    }
    qf = _qf(AnswerFormat.FORM, {"schema": schema})
    with pytest.raises(AnswerMismatchError, match=r"^Enter a number of at least 5$"):
        check_answer(qf, {"a": "yes", "b": "x", "c": 1})
    assert check_answer(qf, {"a": "no", "b": "x", "c": 1}) == {"a": "no"}


def test_schema_only_asserts_a_declared_format():
    # A FREE/EXTERNAL schema that declares one of the three formats has it enforced too,
    # since every answer door flows through the same ``schema_mismatch`` seam.
    schema = {"type": "object", "properties": {"d": {"type": "string", "format": "date"}}, "required": ["d"]}
    check_answer(_qf(AnswerFormat.FREE, {"schema": schema}), {"d": "2024-01-15"})
    with pytest.raises(AnswerMismatchError, match="does not match schema"):
        check_answer(_qf(AnswerFormat.FREE, {"schema": schema}), {"d": "nope"})


def test_schema_only_asserts_a_declared_email_format():
    schema = {"type": "object", "properties": {"e": {"type": "string", "format": "email"}}}
    check_answer(_qf(AnswerFormat.FREE, {"schema": schema}), {"e": "alice@example.org"})
    with pytest.raises(AnswerMismatchError, match="does not match schema at e:"):
        check_answer(_qf(AnswerFormat.FREE, {"schema": schema}), {"e": "dhdhdh"})


def test_free_accepts_any_json_without_a_schema():
    check_answer(_qf(AnswerFormat.FREE), "anything")
    check_answer(_qf(AnswerFormat.FREE), {"a": [1, 2, 3]})
    check_answer(_qf(AnswerFormat.FREE, {}), 42)


def test_free_checks_only_against_a_given_schema():
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    qf = _qf(AnswerFormat.FREE, {"schema": schema})
    check_answer(qf, {"n": 7})
    with pytest.raises(AnswerMismatchError, match="does not match schema"):
        check_answer(qf, {"n": "x"})


def test_external_checks_only_against_a_given_schema():
    # EXTERNAL is verbatim unless the question declared a schema, exactly like FREE.
    check_answer(_qf(AnswerFormat.EXTERNAL, {"url": "https://x"}), {"any": 1})
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    qf = _qf(AnswerFormat.EXTERNAL, {"url": "https://x", "schema": schema})
    check_answer(qf, {"ok": True})
    with pytest.raises(AnswerMismatchError, match="does not match schema"):
        check_answer(qf, {"ok": "nope"})


def test_schema_mismatch_field_paths():
    # ``schema_mismatch`` returns ``(message, field)``: a field-level error names the field
    # (``$``-root and leading ``.`` stripped) in BOTH the message and the bare ``field``; a
    # root-level error and a pathless validator carry ``field=None`` and fall back to the bare
    # message.
    root = schema_mismatch({"y": 1}, {"type": "object", "required": ["x"], "properties": {"x": {"type": "integer"}}})
    assert root == ("answer does not match schema: 'x' is a required property", None)
    field = schema_mismatch({"count": "abc"}, {"type": "object", "properties": {"count": {"type": "integer"}}})
    assert field == ("answer does not match schema at count: 'abc' is not of type 'integer'", "count")
    nested = schema_mismatch(
        {"a": {"b": "x"}},
        {"type": "object", "properties": {"a": {"type": "object", "properties": {"b": {"type": "integer"}}}}},
    )
    assert nested == ("answer does not match schema at a.b: 'x' is not of type 'integer'", "a.b")
    # A malformed stored schema raises SchemaError, whose json_path points into the schema
    # (``properties.x.type``) — a location no answering human owns; the message carries NO
    # "at ..." path, only the bare reason, and the field is ``None``.
    schema_error = schema_mismatch({"x": 1}, {"type": "object", "properties": {"x": {"type": "bogus"}}})
    assert schema_error is not None
    message, field_path = schema_error
    assert field_path is None
    assert "at " not in message
    assert message.startswith("answer does not match schema: ")


@pytest.mark.parametrize(
    ("schema", "answer", "message", "field"),
    [
        (
            {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": {"type": "integer"}},
            {"a": "x", "b": "str"},
            "answer does not match schema at b: 'str' is not of type 'integer'",
            "b",
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "patternProperties": {"^x": {"type": "integer"}},
            },
            {"a": "x", "xb": "str"},
            "answer does not match schema at xb: 'str' is not of type 'integer'",
            "xb",
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "additionalProperties": {"type": "object", "properties": {"c": {"type": "integer"}}},
            },
            {"a": "x", "b": {"c": "str"}},
            "answer does not match schema at b.c: 'str' is not of type 'integer'",
            "b.c",
        ),
    ],
)
def test_form_refuses_a_fault_under_a_key_no_property_declares(
    schema: dict, answer: dict, message: str, field: str
) -> None:
    # A fault located under an answer key the schema governs only through ``additionalProperties`` /
    # ``patternProperties`` belongs to no form field, and the door refuses it naming its location.
    with pytest.raises(AnswerMismatchError) as caught:
        check_answer(_qf(AnswerFormat.FORM, {"schema": schema}), answer)
    assert str(caught.value) == message
    assert caught.value.field == field


# === date bounds / range enforced at the one facet ==========================


def _form(schema: dict, **payload_extra) -> QuestionFormat:
    return _qf(AnswerFormat.FORM, {"schema": schema, **payload_extra})


def test_form_date_bound_raises_naming_the_field():
    schema = {
        "type": "object",
        "properties": {"d": {"type": "string", "format": "date", "minDate": "2024-01-01", "maxDate": "2024-12-31"}},
    }
    check_answer(_form(schema), {"d": "2024-06-01"})
    with pytest.raises(AnswerMismatchError) as exc:
        check_answer(_form(schema), {"d": "2023-01-01"})
    assert exc.value.field == "d"


def test_form_unavailable_day_raises():
    schema = {
        "type": "object",
        "properties": {"d": {"type": "string", "format": "date", "unavailableDates": ["sunday"]}},
    }
    with pytest.raises(AnswerMismatchError) as exc:
        check_answer(_form(schema), {"d": "2024-07-07"})  # a Sunday
    assert exc.value.field == "d"


def test_form_range_order_and_span_enforced():
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 2, "maxDays": 3},
        },
    }
    check_answer(_form(schema), {"start": "2024-01-01", "end": "2024-01-02"})
    with pytest.raises(AnswerMismatchError) as exc:
        check_answer(_form(schema), {"start": "2024-01-05", "end": "2024-01-01"})
    assert exc.value.field == "end"


# === conditional hidden-field removal =======================================


def _conditional_schema(required: list[str] | None = None) -> dict:
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["a", "b"]},
            "detail": {"type": "string", "visibleWhen": {"field": "mode", "equals": "a"}},
        },
    }
    if required is not None:
        schema["required"] = required
    return schema


def test_hidden_field_value_is_dropped_not_faulted():
    # ``detail`` is hidden when mode != "a"; a value submitted for it is DROPPED from the
    # answer the consumer receives, never an error (the degraded show-all path).
    result = check_answer(_form(_conditional_schema()), {"mode": "b", "detail": "leftover"})
    assert result == {"mode": "b"}


def test_visible_field_is_kept():
    result = check_answer(_form(_conditional_schema()), {"mode": "a", "detail": "kept"})
    assert result == {"mode": "a", "detail": "kept"}


def test_hidden_required_field_is_not_demanded():
    # ``detail`` is required but hidden by its predicate — it must not be demanded.
    result = check_answer(_form(_conditional_schema(required=["detail"])), {"mode": "b"})
    assert result == {"mode": "b"}


_TEXT = {"type": "string"}
_NAMED = {"oneOf": [{"const": "", "title": "No preference"}, {"const": "red", "title": "Red"}]}
_LISTED = {"type": "string", "enum": ["", "red"]}


@pytest.mark.parametrize(
    "choice",
    [_NAMED, _LISTED, {"$ref": "#/$defs/choice"}, {"anyOf": [{"$ref": "#/$defs/choice"}, {"type": "null"}]}],
)
@pytest.mark.parametrize("required", [[], ["v"]])
def test_a_blank_the_field_offers_as_a_choice_is_an_answer(choice, required):
    fields = {"type": "object", "properties": {"v": choice}, "required": required}
    inside = {"type": "object", "properties": {"home": fields}}
    definitions = {"$defs": {"choice": _LISTED}}
    assert check_answer(_form({**fields, **definitions}), {"v": ""}) == {"v": ""}
    assert check_answer(_form({**inside, **definitions}), {"home": {"v": ""}}) == {"home": {"v": ""}}


def test_a_blank_a_required_field_does_not_offer_is_no_answer():
    schema = {"type": "object", "properties": {"v": {"type": "string", "enum": ["a", "b"]}}, "required": ["v"]}
    with pytest.raises(AnswerMismatchError, match="This field is required"):
        check_answer(_form(schema), {"v": ""})


# === reaction-fed choice: type-only at submit ===============================


def _reacting_choice_form(schema: dict) -> QuestionFormat:
    return _qf(AnswerFormat.FORM, {"schema": schema, "reactions": {"choices": ["slot"], "submitted": True}})


def test_reaction_fed_choice_accepts_a_value_outside_the_send_enum():
    schema = {"type": "object", "properties": {"slot": {"type": "string", "enum": ["9am", "10am"]}}}
    # A value NOT in the send-time enum passes — membership is the consumer's at submit.
    check_answer(_reacting_choice_form(schema), {"slot": "11am"})


def test_reaction_fed_choice_still_type_checks():
    schema = {"type": "object", "properties": {"slot": {"type": "string", "enum": ["9am"]}}}
    with pytest.raises(AnswerMismatchError):
        check_answer(_reacting_choice_form(schema), {"slot": 5})


def test_form_date_time_range_refuses_a_same_day_earlier_end_instant():
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date-time"},
            "end": {"type": "string", "format": "date-time", "rangeStart": "start"},
        },
    }
    check_answer(_form(schema), {"start": "2026-03-01T09:00:00Z", "end": "2026-03-01T10:00:00Z"})
    with pytest.raises(AnswerMismatchError) as exc:
        check_answer(_form(schema), {"start": "2026-03-01T10:00:00Z", "end": "2026-03-01T09:00:00Z"})
    assert exc.value.field == "end"


@pytest.mark.parametrize(
    ("start_format", "end_format", "start", "end"),
    [
        ("date", "date-time", "2026-03-02", "2026-03-01T23:00:00Z"),
        ("date-time", "date", "2026-03-02T00:30:00+01:00", "2026-03-01"),
    ],
)
def test_form_mixed_range_refuses_an_earlier_written_date(start_format, end_format, start, end):
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": start_format},
            "end": {"type": "string", "format": end_format, "rangeStart": "start"},
        },
    }
    with pytest.raises(AnswerMismatchError) as exc:
        check_answer(_form(schema), {"start": start, "end": end})
    assert exc.value.field == "end"


def test_form_timed_range_refuses_a_same_day_earlier_end_time_on_the_end_time():
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "start_time": {"type": "string", "format": "time", "timeOf": "start"},
            "end_time": {"type": "string", "format": "time", "timeOf": "end"},
        },
    }
    day = {"start": "2026-03-01", "end": "2026-03-01"}
    check_answer(_form(schema), {**day, "start_time": "09:00", "end_time": "10:00"})
    with pytest.raises(AnswerMismatchError, match="The end time must be on or after the start time") as exc:
        check_answer(_form(schema), {**day, "start_time": "10:00", "end_time": "09:00"})
    assert exc.value.field == "end_time"


# === characters no store holds ==============================================


_TEXT_FORM = {"type": "object", "properties": {"note": {"type": "string"}}}


@pytest.mark.parametrize(
    ("question", "answer", "field"),
    [
        pytest.param(_qf(AnswerFormat.TEXT), "a{}b", None, id="text"),
        pytest.param(_qf(AnswerFormat.SELECT, {"options": ["a{}b"]}), "a{}b", None, id="select"),
        pytest.param(_form(_TEXT_FORM), {"note": "a{}b"}, "note", id="form"),
        pytest.param(_qf(AnswerFormat.FREE), "a{}b", None, id="free"),
        pytest.param(_qf(AnswerFormat.FREE), {"a": [1, {"b": "a{}b"}]}, "a[1].b", id="free-nested"),
        pytest.param(_qf(AnswerFormat.FREE), {"a": {"k{}": 1}}, "a", id="free-key"),
        pytest.param(_qf(AnswerFormat.EXTERNAL, {"url": "https://x"}), {"note": "a{}b"}, "note", id="external"),
    ],
)
@pytest.mark.parametrize(
    ("character", "named"), [("\x00", "U+0000"), ("\ud800", "U+D800"), ("\udfff", "U+DFFF")], ids=["nul", "high", "low"]
)
def test_an_answer_holding_a_character_no_store_holds_is_refused(question, answer, field, character, named):
    def with_character(value):
        if isinstance(value, str):
            return value.replace("{}", character)
        if isinstance(value, dict):
            return {with_character(key): with_character(item) for key, item in value.items()}
        return [with_character(item) for item in value] if isinstance(value, list) else value

    question = question.model_copy(update={"format_payload": with_character(question.format_payload)})
    with pytest.raises(AnswerMismatchError) as caught:
        check_answer(question, with_character(answer))
    assert str(caught.value) == f"answer holds a character that cannot be stored ({named})"
    assert caught.value.field == field


@pytest.mark.parametrize("answer", ["line\n\ttab \x01", "\U0001f600", "\\u0000", {"k\ufffd": ["\ue000"]}])
def test_an_answer_of_storable_characters_is_kept(answer):
    assert check_answer(_qf(AnswerFormat.FREE), answer) == answer


def test_an_unstorable_character_in_a_hidden_field_is_dropped_with_it():
    result = check_answer(_form(_conditional_schema()), {"mode": "b", "detail": "a\x00b"})
    assert result == {"mode": "b"}


def test_a_deeply_nested_answer_is_searched_to_its_end():
    answer: list = ["a\x00b"]
    for _ in range(5000):
        answer = [answer]
    with pytest.raises(AnswerMismatchError, match="cannot be stored"):
        check_answer(_qf(AnswerFormat.FREE), answer)


def test_a_refusal_naming_a_key_that_holds_a_lone_surrogate_can_be_sent():
    schema = {"type": "object", "additionalProperties": {"type": "integer"}}
    with pytest.raises(AnswerMismatchError) as caught:
        check_answer(_form(schema), {"b\ud800": "x"})
    assert caught.value.field == "['b\ufffd']"
    assert str(caught.value) == "answer does not match schema at ['b\ufffd']: 'x' is not of type 'integer'"


async def test_a_question_refusing_an_unstorable_answer_stays_open_for_another(
    monkeypatch, fake_redis, fake_client_ctx
):
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    for door in (ops, callback_claim):
        monkeypatch.setattr(door, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(door, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id="i1",
        group_id="g1",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key("i1"),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
    )
    await store.add(fake_redis, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)

    with deployment_caller():
        for answer in ("a\x00b", ops.PersonReply("a\x00b")):
            with pytest.raises(BadRequestError, match=r"^answer holds a character that cannot be stored \(U\+0000\)$"):
                await ops.answer_interaction("i1", answer)
        reply = await router.callback(
            http_request(
                "POST",
                "/api/interactions/callback/x",
                body=b'{"answer": "a\\u0000b"}',
                path_params={"ticket": "TKT"},
                after_body="disconnect",
            )
        )
        assert reply.status_code == 400
        assert response_json(reply)["retry_in_place"] is True

        assert (await ops.answer_interaction("i1", "ab"))["status"] == "answered"
    state = await store.get_state(fake_redis, "i1")
    assert state is not None
    assert state.response is not None
    assert state.response.answer == "ab"


_DRAFT_07 = "http://json-schema.org/draft-07/schema#"


@pytest.mark.parametrize("fmt", [AnswerFormat.FREE, AnswerFormat.FORM, AnswerFormat.EXTERNAL])
@pytest.mark.parametrize("price", [19.99, 0.07, 1.1, 1e22, 3, pytest.param(10**400, id="past a float")])
def test_a_multiple_of_a_decimal_step_is_accepted(fmt, price):
    schema = {"type": "object", "properties": {"price": {"type": "number", "multipleOf": 0.01}}}
    assert check_answer(_qf(fmt, {"schema": schema}), {"price": price}) == {"price": price}


@pytest.mark.parametrize("schema", [{"multipleOf": 0.01}, {"$schema": _DRAFT_07, "multipleOf": 0.01}])
def test_a_number_between_two_decimal_steps_is_refused(schema):
    question = _qf(AnswerFormat.FREE, {"schema": {"properties": {"price": schema}}})
    with pytest.raises(AnswerMismatchError, match=r"at price: 19\.995 is not a multiple of 0\.01$"):
        check_answer(question, {"price": 19.995})


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_a_number_that_is_not_finite_is_a_multiple_of_nothing(value):
    assert schema_mismatch(value, {"multipleOf": 0.01}) == (
        f"answer does not match schema: {value!r} is not a multiple of 0.01",
        None,
    )


def test_a_subschema_naming_its_dialect_judges_a_decimal_step_as_the_root_does():
    schema = {"properties": {"price": {"$schema": _DRAFT_07, "multipleOf": 0.01}}}
    assert schema_mismatch({"price": 19.99}, schema) is None


def test_form_refuses_an_answer_lacking_a_required_name_no_property_declares():
    question = _form({"type": "object", "properties": {"size": {"type": "string"}}, "required": ["sizes"]})
    with pytest.raises(AnswerMismatchError) as exc:
        check_answer(question, {"size": "m"})
    assert exc.value.field == "sizes"
    assert check_answer(question, {"sizes": "m"}) == {"sizes": "m"}
