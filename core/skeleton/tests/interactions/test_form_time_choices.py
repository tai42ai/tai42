"""A time field's choices are read as times, by the one spelling its answer has, from the send to the answer."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.channels import ChannelNotification
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, QuestionFormat

from tai42_skeleton.interactions.answer_check import check_answer
from tai42_skeleton.interactions.ask.validate import validate_ask_arguments
from tai42_skeleton.interactions.form_schema import validate_channel_form_schema
from tai42_skeleton.interactions.moving_dates import message_with_dates_written
from tai42_skeleton.interactions.reaction import _validate_update
from tai42_skeleton.routers.interactions.form_controls import _choice_triples

_ZONE = "Europe/Paris"
_CASES = [
    ("time", "9:30", "14:00", "09:30"),
    ("date-time", "2026-07-01T09:30", "2026-07-02T09:30:00Z", "2026-07-01T09:30:00+02:00"),
]
_LISTS = ["enum", "named", "sent"]


def _form(kind: str, time_format: str, *picks: str, **note: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
    # A form whose ``at`` lists ``picks`` as ``kind`` says, and the data sent beside it.
    at: dict[str, Any] = {"type": "string", "format": time_format}
    data = None
    if kind == "enum":
        at["enum"] = list(picks)
    elif kind == "named":
        at["oneOf"] = [{"const": pick, "title": f"At {pick}"} for pick in picks]
    else:
        at["control"] = "radio"
        data = {"options": {"at": [{"value": pick} for pick in picks]}}
    return {"type": "object", "properties": {"at": at, "note": {"type": "string", **note}}}, data


async def _asked(schema: dict[str, Any], data: Any, zone: str | None = _ZONE) -> QuestionFormat:
    asked = await validate_ask_arguments(
        "When?",
        answer_format="form",
        options=None,
        schema=schema,
        data=data,
        pages=None,
        timeout=5,
        link=None,
        verifier=None,
        channel=None,
        recipient=None,
        audience=None,
        mode="sync",
        expiry_at=None,
        to="user",
        payload=None,
        time_zone=zone,
    )
    payload = {"schema": asked.schema, "data": None if asked.data is None else asked.data.model_dump(exclude_none=True)}
    return QuestionFormat(answer_format=AnswerFormat.FORM, format_payload=payload, time_zone=zone)


def _drawn(question: QuestionFormat) -> list[tuple[str, str, str | None]]:
    payload = question.format_payload or {}
    sent = ((payload["data"] or {}).get("options") or {}).get("at")
    return _choice_triples(payload["schema"]["properties"]["at"], sent) or []


@pytest.mark.parametrize("kind", _LISTS)
@pytest.mark.parametrize(("time_format", "listed", "other", "written"), _CASES)
async def test_a_pick_is_taken_as_it_is_drawn_and_as_it_was_listed(
    kind: str, time_format: str, listed: str, other: str, written: str
) -> None:
    shown = {"visibleWhen": {"field": "at", "equals": listed}}
    question = await _asked(*_form(kind, time_format, listed, other, **shown))
    choices = _drawn(question)
    assert [value for value, *_ in choices] == [written, other]
    assert [name for _, name, *_ in choices] == (
        [f"At {listed}", f"At {other}"] if kind == "named" else [listed, other]
    )
    for pick in (listed, written):
        assert check_answer(question, {"at": pick, "note": "x"}) == {"at": written, "note": "x"}
    assert check_answer(question, {"at": other, "note": "x"}) == {"at": other}
    unlisted = "10:00" if time_format == "time" else "2026-07-03T09:30:00Z"
    with pytest.raises(AnswerMismatchError, match="Choose one of the offered options"):
        check_answer(question, {"at": unlisted})


@pytest.mark.parametrize("kind", _LISTS)
@pytest.mark.parametrize(("time_format", "listed", "other", "written"), _CASES)
async def test_a_question_judged_by_its_declared_form_takes_its_own_choices(
    kind: str, time_format: str, listed: str, other: str, written: str
) -> None:
    schema, data = _form(kind, time_format, listed, other)
    question = QuestionFormat(
        answer_format=AnswerFormat.FORM, format_payload={"schema": schema, "data": data}, time_zone=_ZONE
    )
    for pick in (listed, written):
        assert check_answer(question, {"at": pick}) == {"at": written}


@pytest.mark.parametrize("kind", _LISTS)
@pytest.mark.parametrize("prefilled", ["9:30", "09:30"])
async def test_a_choice_is_prefilled_in_either_spelling(kind: str, prefilled: str) -> None:
    schema, data = _form(kind, "time", "9:30", "14:00")
    question = await _asked(schema, {**(data or {}), "values": {"at": prefilled}})
    assert (question.format_payload or {})["data"]["values"] == {"at": "09:30"}


@pytest.mark.parametrize("test", [{"equals": "9:30"}, {"in": ["9:30", "11:00"]}])
async def test_a_condition_reads_a_typed_time_as_a_time(test: dict[str, Any]) -> None:
    schema, _ = _form("sent", "time", visibleWhen={"field": "at", **test})
    del schema["properties"]["at"]["control"]
    question = await _asked(schema, None)
    for typed in ("9:30", "09:30"):
        assert check_answer(question, {"at": typed, "note": "x"}) == {"at": "09:30", "note": "x"}
    assert check_answer(question, {"at": "10:00", "note": "x"}) == {"at": "10:00"}


@pytest.mark.parametrize("kind", _LISTS)
async def test_a_time_written_in_two_spellings_is_one_choice_and_one_value(kind: str) -> None:
    both = {"visibleWhen": {"field": "at", "in": ["9:30", "09:30"]}}
    question = await _asked(*_form(kind, "time", "9:30", "09:30", "14:00", **both))
    assert [(value, name) for value, name, _ in _drawn(question)] == [
        ("09:30", "At 9:30" if kind == "named" else "9:30"),
        ("14:00", "At 14:00" if kind == "named" else "14:00"),
    ]
    schema = (question.format_payload or {})["schema"]
    assert schema["properties"]["note"]["visibleWhen"]["in"] == ["09:30"]
    validate_channel_form_schema(schema)


async def test_a_multiple_choice_of_times_takes_its_own_choices() -> None:
    items = {"type": "string", "format": "time", "enum": ["9:30", "14:00"]}
    question = await _asked({"type": "object", "properties": {"at": {"type": "array", "items": items}}}, None)
    assert [value for value, *_ in _drawn(question)] == ["09:30", "14:00"]
    for picks in (["9:30", "14:00"], ["09:30", "14:00"]):
        assert check_answer(question, {"at": picks}) == {"at": ["09:30", "14:00"]}


async def test_a_list_of_texts_stays_as_it_is() -> None:
    schema, _ = _form("enum", "time", "9:30", "09:30", visibleWhen={"field": "at", "equals": "9:30"})
    del schema["properties"]["at"]["format"]
    question = await _asked(schema, None)
    assert (question.format_payload or {})["schema"] == schema
    assert check_answer(question, {"at": "9:30", "note": "x"}) == {"at": "9:30", "note": "x"}
    assert check_answer(question, {"at": "09:30", "note": "x"}) == {"at": "09:30"}


@pytest.mark.parametrize("message", [ChannelNotification, AnswerPart])
def test_a_message_carries_its_forms_choices_written(message: type[Any]) -> None:
    schema, data = _form("sent", "time", "9:30", "14:00", visibleWhen={"field": "at", "equals": "9:30"})
    sent = message_with_dates_written(
        message(message="When?", schema=schema, data={**(data or {}), "values": {"at": "9:30"}})
    )
    assert sent.schema["properties"]["note"]["visibleWhen"] == {"field": "at", "equals": "09:30"}
    assert sent.data.model_dump(exclude_none=True) == {
        "values": {"at": "09:30"},
        "options": {"at": [{"value": "09:30", "label": "9:30"}, {"value": "14:00"}]},
    }


def test_a_reaction_may_list_a_time_the_form_was_sent_with_in_either_spelling() -> None:
    schema, _ = _form("enum", "time", "9:30", "14:00")
    written = _validate_update({"options": {"at": [{"value": "9:30"}]}}, schema, {"schema": schema}, _ZONE)
    assert written == {"options": {"at": [{"value": "09:30", "label": "9:30"}]}}


def test_a_list_a_reaction_sends_is_written() -> None:
    schema, _ = _form("sent", "date-time")
    update = {
        "options": {"at": [{"value": "2026-07-01T09:30", "label": "Morning"}]},
        "values": {"at": "2026-07-01T09:30"},
    }
    payload = {"schema": schema, "reactions": {"choices": ["at"], "submitted": True}}
    written = _validate_update(update, schema, payload, _ZONE)
    instant = "2026-07-01T09:30:00+02:00"
    assert written == {"options": {"at": [{"value": instant, "label": "Morning"}]}, "values": {"at": instant}}


def _group(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": fields}


def _rows(item: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": item}


# How a form's ``fields`` stand at a depth, and how the values of that depth stand in its answer.
_DEPTHS: dict[str, tuple[Any, Any]] = {
    "top": (lambda fields: _group(**fields), lambda values: values),
    "group": (lambda fields: _group(in_=_group(**fields)), lambda values: {"in_": values}),
    "row": (lambda fields: _group(in_=_rows(_group(**fields))), lambda values: {"in_": [values, values]}),
    "group in a row": (
        lambda fields: _group(in_=_rows(_group(deep=_group(**fields)))),
        lambda values: {"in_": [{"deep": values}]},
    ),
    "rows in a group": (
        lambda fields: _group(in_=_group(deep=_rows(_group(**fields)))),
        lambda values: {"in_": {"deep": [values]}},
    ),
    "allOf": (lambda fields: _group(in_={"allOf": [_group(**fields)]}), lambda values: {"in_": values}),
    "$ref": (
        lambda fields: {**_group(in_={"$ref": "#/$defs/Group"}), "$defs": {"Group": _group(**fields)}},
        lambda values: {"in_": values},
    ),
    "optional": (
        lambda fields: _group(in_={"anyOf": [_group(**fields), {"type": "null"}]}),
        lambda values: {"in_": values},
    ),
}


@pytest.mark.parametrize("depth", list(_DEPTHS))
@pytest.mark.parametrize(("time_format", "listed", "other", "written"), _CASES)
async def test_a_time_is_a_time_at_every_depth(
    depth: str, time_format: str, listed: str, other: str, written: str
) -> None:
    form, answer = _DEPTHS[depth]
    time = {"type": "string", "format": time_format}
    fields = {
        "at": {**time, "enum": [listed, other]},
        "typed": time,
        "note": {"type": "string", "visibleWhen": {"field": "at", "equals": listed}},
        "text": {"type": "string", "enum": [listed]},
    }
    for question in (
        await _asked(form(fields), None),
        QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={"schema": form(fields)}, time_zone=_ZONE),
    ):
        for given in (listed, written):
            sent = answer({"at": given, "typed": given, "note": "x", "text": listed})
            taken = answer({"at": written, "typed": written, "note": "x", "text": listed})
            assert check_answer(question, sent) == taken
