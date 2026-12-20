"""The value-free rendering of a pydantic refusal: the declared field path beside the rule."""

from __future__ import annotations

import inspect
from typing import Any, cast

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from tai42_kit.model_refusals import refusals_text, unknown_field_text


def test_refusals_text_renders_a_refusal_of_any_validated_annotation() -> None:
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(list[str]).validate_python(["a", 5])
    assert refusals_text(list[str], excinfo.value) == "1: Input should be a valid string"
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(list[str]).validate_python("secret-value")
    assert refusals_text(list[str], excinfo.value) == "Input should be a valid list"


def test_an_undeclared_key_is_refused_by_its_place() -> None:
    class Body(BaseModel, extra="forbid"):
        name: str = ""

    given = {"nmae": "x"}
    with pytest.raises(ValidationError) as excinfo:
        Body.model_validate(given)
    assert unknown_field_text("nmae") == "unknown field nmae"
    assert refusals_text(Body, excinfo.value, given=given) == unknown_field_text("nmae")


class _Row(BaseModel):
    count: int


async def _call(limit: int, rows: list[_Row] | None = None, **extra: int) -> None:
    """A call whose signature the refused arguments were validated as."""


def test_refusals_text_steps_through_a_signatures_parameters_and_stops_at_a_key_it_does_not_name() -> None:
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(cast(Any, _call)).validate_python(
            {"rows": [{"count": 1}, {"count": "secret-value"}], "secret-key": "x"}
        )
    assert refusals_text(inspect.signature(_call, eval_str=True), excinfo.value) == (
        "limit: Missing required argument; "
        "rows.1.count: Input should be a valid integer, unable to parse string as an integer; "
        "Input should be a valid integer, unable to parse string as an integer"
    )
