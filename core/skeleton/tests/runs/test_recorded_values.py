"""An exception's recorded text: its type's name and its own text, or the name alone where it has none."""

from __future__ import annotations

import pytest

from tai42_skeleton.runs.recorded_values import named_error_text


@pytest.mark.parametrize(
    ("error", "text"),
    [(ValueError("it broke"), "ValueError: it broke"), (ValueError(), "ValueError")],
    ids=["with a text", "with none"],
)
def test_a_named_error_text_is_the_type_s_name_alone_where_the_error_has_no_text(error: Exception, text: str) -> None:
    assert named_error_text(error) == text
