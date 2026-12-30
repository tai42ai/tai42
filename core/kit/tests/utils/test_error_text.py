"""A failure's text: an exception's own, its type's name beside it, or in its place where it gives none."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.utils.error_text import error_text, failure_text, named_error_text


class _RaisingTextError(Exception):
    def __str__(self) -> str:
        raise LookupError("the error's detail is gone")


class _WrongTextError(Exception):
    def __str__(self) -> Any:
        return {"detail": "no text"}


@pytest.mark.parametrize(
    ("error", "text"),
    [(ValueError("it broke"), "ValueError: it broke"), (ValueError(), "ValueError")],
    ids=["with a text", "with none"],
)
def test_a_named_error_text_is_the_type_s_name_alone_where_the_error_has_no_text(error: Exception, text: str) -> None:
    assert named_error_text(error) == text


@pytest.mark.parametrize("error", [_RaisingTextError(), _WrongTextError()], ids=["raises", "returns no text"])
def test_an_error_that_gives_no_text_is_recorded_by_its_type_s_name(error: Exception) -> None:
    assert (error_text(error), named_error_text(error)) == (type(error).__name__, type(error).__name__)


def test_what_an_error_s_text_method_raised_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    error_text(_RaisingTextError())
    [record] = caplog.records
    assert record.getMessage() == "the text of a _RaisingTextError cannot be read"
    assert record.exc_info is not None


def test_a_failure_s_text_holds_no_character_a_store_refuses() -> None:
    assert failure_text("a\x00b\ud800c") == "a\ufffdb\ufffdc"
    assert error_text(ValueError("a\x00b")) == "a\ufffdb"
