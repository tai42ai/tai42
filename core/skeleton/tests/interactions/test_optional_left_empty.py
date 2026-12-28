"""An optional field of a form left empty: judged and stored as it came, whatever it holds."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, QuestionFormat

from tai42_skeleton.interactions.answer_check import check_answer

_TEXT = {"type": "string"}
_LINES = {"type": "array", "items": _TEXT}
_HOME = {"type": "object", "properties": {"street": _TEXT, "mails": _LINES}, "required": ["street"]}


def _question(properties: dict[str, Any], **schema: Any) -> QuestionFormat:
    payload = {"schema": {"type": "object", "properties": properties, **schema}}
    return QuestionFormat(answer_format=AnswerFormat.FORM, format_payload=payload)


@pytest.mark.parametrize(
    ("prop", "left"),
    [
        (_TEXT, ""),
        (_TEXT, " "),
        ({"type": "string", "enum": ["", "red"]}, ""),
        (_LINES, []),
        (_LINES, [""]),
        (_LINES, ["", "Ann", " "]),
        ({"type": "array", "items": {"type": "string", "enum": ["a", "b"]}}, []),
        (_HOME, {"street": ""}),
        (_HOME, {"street": "", "mails": [""]}),
        (_HOME, {"street": "Elm", "mails": ["", "a"]}),
        ({"type": "array", "items": _HOME}, [{"street": "", "mails": []}]),
        ({"type": ["string", "null"]}, None),
    ],
)
def test_it_is_stored_as_it_came(prop: dict[str, Any], left: Any) -> None:
    assert check_answer(_question({"v": prop}), {"v": left}) == {"v": left}


@pytest.mark.parametrize(
    ("prop", "left", "sentence"),
    [
        ({"type": "string", "format": "email"}, "", "Enter a valid email address"),
        ({"type": "string", "format": "date"}, "", "Enter a date as YYYY-MM-DD"),
        ({"type": "string", "enum": ["a", "b"]}, "", "Choose one of the offered options"),
        ({"type": "string", "minLength": 3}, "", "Enter at least 3 characters"),
        ({**_LINES, "minItems": 2}, [], "Choose at least 2 options"),
        (_HOME, {}, "This field is required"),
    ],
)
def test_the_checks_of_its_schema_hold(prop: dict[str, Any], left: Any, sentence: str) -> None:
    with pytest.raises(AnswerMismatchError, match=sentence) as exc:
        check_answer(_question({"v": prop}), {"v": left})
    assert exc.value.field == "v"


@pytest.mark.parametrize(
    ("controlling", "rule", "left", "shown"),
    [
        (_TEXT, {"equals": ""}, "", True),
        (_TEXT, {"in": ["", "0"]}, "", True),
        (_TEXT, {"notEmpty": True}, "", False),
        (_TEXT, {"notEmpty": True}, " ", True),
        (_LINES, {"notEmpty": True}, [], False),
        (_LINES, {"notEmpty": True}, [""], True),
        (_HOME, {"notEmpty": True}, {"street": ""}, True),
    ],
)
def test_the_fields_it_shows_and_hides(
    controlling: dict[str, Any], rule: dict[str, Any], left: Any, shown: bool
) -> None:
    question = _question({"by": controlling, "why": {"type": "string", "visibleWhen": {"field": "by", **rule}}})
    answer = {"by": left, "why": "x"}
    assert check_answer(question, answer) == (answer if shown else {"by": left})
