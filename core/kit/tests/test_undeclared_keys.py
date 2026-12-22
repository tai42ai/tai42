"""The place of a key nothing declares, read from a pydantic refusal and the value it refused."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Annotated, Any, Literal, TypedDict, cast

import pytest
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, with_config

from tai42_kit.model_refusals import read_refusals, refusals_text
from tai42_kit.undeclared_keys import undeclared_key


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Named(_Closed):
    name: str


class _Linked(_Closed):
    url: str = Field(alias="linkUrl", max_length=3)


class _Picture(_Closed):
    kind: Literal["picture"]
    picture: _Named | None = None


class _Sound(_Closed):
    kind: Literal["sound"]
    length: int = 0


@with_config(ConfigDict(extra="forbid"))
class _Typed(TypedDict):
    size: int


async def _call(
    item: _Named | None = None,
    items: list[_Named | _Linked] | None = None,
    by_name: dict[str, _Named] | None = None,
    part: Annotated[_Picture | _Sound, Field(discriminator="kind")] | None = None,
    typed: _Typed | None = None,
) -> None:
    """A call that takes no other argument."""


async def _open(item: _Named, **extra: _Named) -> None:
    """A call that takes any other argument holding a name."""


def _refused(call: Callable[..., Any], given: dict[str, Any]) -> ValidationError:
    adapter: TypeAdapter[Any] = TypeAdapter(cast(Any, call))
    with pytest.raises(ValidationError) as caught:
        adapter.validate_python(given)
    return caught.value


def _places(call: Callable[..., Any], given: dict[str, Any]) -> list[str]:
    signature = inspect.signature(call, eval_str=True)
    places = [undeclared_key(signature, given, error) for error in _refused(call, given).errors()]
    return sorted({place for place in places if place is not None})


@pytest.mark.parametrize(
    ("given", "places"),
    [
        ({"colour": 1, "shade": 2}, ["colour", "shade"]),
        ({"item": {"name": "n", "colour": 1}}, ["item.colour"]),
        ({"items": [{"name": "n"}, {"name": "n", "colour": 1}]}, ["items.1.colour"]),
        ({"by_name": {"mine": {"name": "n", "colour": 1}}}, ["by_name.mine.colour"]),
        ({"part": {"kind": "sound", "colour": 1}}, ["part.colour"]),
        ({"part": {"kind": "sound", "picture": 1}}, ["part.picture"]),
        ({"part": {"kind": "picture", "picture": {"name": "n"}, "colour": 1}}, ["part.colour"]),
        ({"part": {"kind": "picture", "picture": {"name": "n", "colour": 1}}}, ["part.picture.colour"]),
        ({"typed": {"size": 1, "colour": 1}}, ["typed.colour"]),
    ],
)
def test_a_key_nothing_declares_is_found_at_its_place(given: dict[str, Any], places: list[str]) -> None:
    assert _places(_call, given) == places


def test_a_key_another_form_of_a_union_takes_is_declared() -> None:
    assert _places(_call, {"items": [{"linkUrl": "too long"}]}) == []


def test_an_open_calls_own_arguments_are_declared_and_their_keys_are_read() -> None:
    assert _places(_open, {"item": {"name": "n"}, "other": {"name": "n", "colour": 1}}) == ["other.colour"]


def test_refusals_text_names_the_undeclared_keys_of_the_value_it_is_given() -> None:
    given = {"item": {"colour": "a-given-value"}, "shade": 1}
    exc = _refused(_call, given)
    signature = inspect.signature(_call, eval_str=True)
    assert refusals_text(signature, exc, given=given) == (
        "item.name: Field required; unknown field item.colour; unknown field shade"
    )
    assert refusals_text(signature, exc) == (
        "item.name: Field required; item: Extra inputs are not permitted; Unexpected keyword argument"
    )


@pytest.mark.parametrize(
    ("given", "text", "unknown_fields_alone"),
    [
        ({"shade": 1, "item": {"name": "n", "colour": 1}}, "unknown field item.colour; unknown field shade", True),
        ({"item": {"colour": 1}}, "item.name: Field required; unknown field item.colour", False),
        ({"item": {}}, "item.name: Field required", False),
    ],
)
def test_refusals_say_whether_unknown_keys_are_all_they_name(
    given: dict[str, Any], text: str, unknown_fields_alone: bool
) -> None:
    refusals = read_refusals(inspect.signature(_call, eval_str=True), _refused(_call, given), given)
    assert (refusals.text, refusals.unknown_fields_alone) == (text, unknown_fields_alone)
