"""What a row holds: an exception's text, its type's name beside it or in its place where it gives none, and a value."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from tai42_contract.secrets import SecretValue

from tai42_skeleton.runs import recorded_values
from tai42_skeleton.runs.recorded_values import error_text, named_error_text, row_json, row_value

from .._textless_errors import RaisingTextError, textless_errors


@pytest.mark.parametrize(
    ("error", "text"),
    [(ValueError("it broke"), "ValueError: it broke"), (ValueError(), "ValueError")],
    ids=["with a text", "with none"],
)
def test_a_named_error_text_is_the_type_s_name_alone_where_the_error_has_no_text(error: Exception, text: str) -> None:
    assert named_error_text(error) == text


@textless_errors
def test_an_error_that_gives_no_text_is_recorded_by_its_type_s_name(error: Exception) -> None:
    assert (error_text(error), named_error_text(error)) == (type(error).__name__, type(error).__name__)


def test_what_an_error_s_text_method_raised_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    error_text(RaisingTextError())
    [record] = caplog.records
    assert record.getMessage() == "the text of a RaisingTextError cannot be read"
    assert record.exc_info is not None


class _Live:
    """An object no JSON encoder renders."""

    def __str__(self) -> str:
        return "a live object"


@pytest.mark.parametrize(
    "value",
    [
        {"items": [1, 2.5, True, None, "\u00e9", 2**80], "empty": {}},
        ["NaN", "-Infinity", "the six characters \\u0000"],
        {uuid.UUID(int=1): 1, 2: "two"},
        {"token": SecretValue("s3cr3t"), "live": _Live()},
        "text",
        None,
    ],
    ids=["json", "spellings in text", "keys", "secret and object", "text", "none"],
)
def test_a_value_s_json_reads_back_as_the_value_the_row_holds(value: Any) -> None:
    assert json.loads(row_json(value).encoded) == row_value(value)


@pytest.mark.parametrize("beside", [None, SecretValue("s3cr3t")], ids=["json", "beside a secret"])
@pytest.mark.parametrize("encode", [row_json, row_value])
@pytest.mark.parametrize(
    "refused",
    [float("nan"), float("-inf"), "lone \ud83d", 10**4400],
    ids=["nan", "infinity", "surrogate", "an integer past the digits json.loads reads"],
)
def test_a_value_its_reader_or_the_wire_refuses_is_refused(encode: Any, refused: Any, beside: Any) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 -- the message is the encoder's own
        encode({"held": [refused], "beside": beside})


@pytest.mark.parametrize("value", ["cut\x00off", {"a\x00key": ["cut\x00off"]}], ids=["text", "nested"])
def test_a_nul_is_encoded_for_a_json_column_and_refused_for_a_jsonb_one(value: Any) -> None:
    assert json.loads(row_json(value).encoded) == value
    with pytest.raises(ValueError, match=r"^a NUL character is not stored$"):
        row_value(value)


def test_a_json_value_is_encoded_in_one_pass_with_no_copy_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    def copied(_value: Any) -> Any:
        raise AssertionError("the value was copied")

    monkeypatch.setattr(recorded_values, "json_value", copied)
    assert json.loads(row_json({"items": [1, None, "text"]}).encoded) == {"items": [1, None, "text"]}
