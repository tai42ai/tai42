"""Tests for the serialized size of a JSON value."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_contract.json_size import json_size_bytes


@pytest.mark.parametrize(
    ("value", "size"),
    [("a", 3), ("é", 4), ("א", 4), ("😀", 6), ({"a": 1}, 7), ({"é": ["א", None]}, 18)],
)
def test_the_size_is_the_compact_texts_utf8_bytes(value: Any, size: int) -> None:
    assert json_size_bytes(value) == size


@pytest.mark.parametrize("number", [float("nan"), float("inf")])
def test_a_number_that_is_not_finite_raises(number: float) -> None:
    with pytest.raises(ValueError, match="not JSON compliant"):
        json_size_bytes({"n": number})


def test_a_value_with_no_json_form_raises() -> None:
    with pytest.raises(TypeError, match="not JSON serializable"):
        json_size_bytes({"o": object()})
