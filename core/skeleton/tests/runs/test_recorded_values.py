"""An exception's recorded text: its own, its type's name beside it or in its place where it gives none."""

from __future__ import annotations

import pytest

from tai42_skeleton.runs.recorded_values import error_text, named_error_text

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
