"""The one check of a place's lines: their own form alone."""

from __future__ import annotations

import pytest
from tai42_contract.media_formats import ConversionLine

from tai42_skeleton.media_formats.lines import ConversionLinesRefusedError, check_lines

_PDF = "application/pdf"
_TEXT = "text/plain"


def _line(from_format: str, to_format: str) -> ConversionLine:
    return ConversionLine(from_format=from_format, to_format=to_format)


def test_two_lines_of_one_from_format_are_refused_by_that_format():
    with pytest.raises(ConversionLinesRefusedError) as refused:
        check_lines([_line(_PDF, _TEXT), _line("text/csv", _TEXT), _line(_PDF, "image/png")])
    assert str(refused.value) == "application/pdf is converted by two lines: a place has one line per from-format"


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param([], id="no line"),
        pytest.param([(_PDF, _TEXT), ("text/csv", _TEXT)], id="two from-formats to one format"),
        pytest.param([(_PDF, _TEXT), (_TEXT, _PDF)], id="a pair and its reverse"),
        pytest.param([("application/x-acme", "image/x-acme")], id="formats not offered, a pair with no conversion"),
    ],
)
def test_lines_of_a_right_form_pass_whatever_is_declared(lines):
    check_lines([_line(*pair) for pair in lines])
