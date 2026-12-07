"""The value-free rendering of a pydantic refusal: the declared field path beside the rule."""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from tai42_skeleton.model_refusals import refusals_text


def test_refusals_text_renders_a_refusal_of_any_validated_annotation() -> None:
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(list[str]).validate_python(["a", 5])
    assert refusals_text(list[str], excinfo.value) == "1: Input should be a valid string"
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(list[str]).validate_python("secret-value")
    assert refusals_text(list[str], excinfo.value) == "Input should be a valid list"
