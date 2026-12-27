"""JSON rendering that refuses a NaN or an infinity rather than rendering it as ``null``."""

from __future__ import annotations

import json
import math
from collections import deque
from typing import Any

import pytest
from pydantic import BaseModel
from tests._deep_json import deepest_json_array
from tests.tools._answer_cases import nested_lists

from tai42_skeleton.utils import finite_json as finite_json_module
from tai42_skeleton.utils.finite_json import (
    NonFiniteNumberError,
    UnstorableJsonError,
    finite_json,
    finite_model_json,
    readable_json,
    readable_model_json,
    refuse_non_finite_floats,
)


class _Reading(BaseModel):
    value: Any
    note: str = "n"


class _Readings(BaseModel):
    rows: list[_Reading]


@pytest.mark.parametrize(
    ("rendered", "shown"),
    [
        (math.nan, "nan"),
        ({"a": {"b": math.inf}}, "inf"),
        ([1, (2.0, -math.inf)], "-inf"),
        ({"s": {math.nan}}, "nan"),
        ({"window": deque([1.0, math.nan])}, "nan"),
    ],
    ids=["scalar", "nested-dict", "list-of-tuple", "set", "deque"],
)
def test_a_non_finite_float_anywhere_is_refused_naming_the_subject(rendered: object, shown: str):
    with pytest.raises(NonFiniteNumberError, match=rf"^the reading holds a number JSON cannot carry \({shown}\)$"):
        refuse_non_finite_floats(rendered, "the reading")


def test_finite_values_pass():
    refuse_non_finite_floats({"a": [1, 2.5, -0.0, "nan", None, True], "b": (1e308,)}, "the reading")


def test_a_model_renders_as_its_own_json_when_every_number_is_finite():
    model = _Readings(rows=[_Reading(value={"x": 1.5})])
    assert finite_model_json(model, "the readings") == model.model_dump_json()


def test_a_model_nesting_a_non_finite_float_is_refused_never_rendered_as_null():
    model = _Readings(rows=[_Reading(value={"x": [math.nan]})])
    with pytest.raises(NonFiniteNumberError, match=r"the readings holds a number JSON cannot carry \(nan\)"):
        finite_model_json(model, "the readings")


def test_a_model_holding_a_non_finite_float_in_a_deque_is_refused_never_rendered_as_null():
    with pytest.raises(NonFiniteNumberError, match=r"^the reading holds a number JSON cannot carry \(nan\)$"):
        readable_model_json(_Reading(value=deque([1.0, math.nan])), "the reading")


def test_a_model_holding_a_list_that_holds_itself_is_refused(monkeypatch: pytest.MonkeyPatch):
    def never_ends(rendered: object, subject: str) -> None:
        raise AssertionError("the search ran over a value that holds itself")

    monkeypatch.setattr(finite_json_module, "refuse_non_finite_floats", never_ends)
    value: list[Any] = []
    value.append(value)
    with pytest.raises(UnstorableJsonError, match=r"^the reading cannot be stored and read back: .*Circular reference"):
        readable_model_json(_Reading(value=value), "the reading")


def test_a_model_renders_without_its_excluded_fields():
    model = _Reading(value=1.5)
    assert finite_model_json(model, "the reading", exclude={"note"}) == '{"value":1.5}'


def test_an_excluded_field_is_not_checked():
    model = _Reading(value=1.5, note="n").model_copy(update={"note": math.nan})
    assert finite_model_json(model, "the reading", exclude={"note"}) == '{"value":1.5}'


def test_the_deepest_model_that_reads_back_is_rendered():
    model = _Reading(value=nested_lists(199))
    assert _Reading.model_validate_json(readable_model_json(model, "the reading")) == model


@pytest.mark.parametrize("value", [nested_lists(200), nested_lists(300), 10**4300], ids=["read", "written", "digits"])
def test_a_model_that_does_not_read_back_is_refused_naming_the_subject(value: object):
    with pytest.raises(UnstorableJsonError, match=r"^the reading cannot be stored and read back: "):
        readable_model_json(_Reading(value=value), "the reading")


def test_a_model_to_read_back_holding_a_non_finite_float_is_refused_as_one():
    with pytest.raises(NonFiniteNumberError, match=r"^the reading holds a number JSON cannot carry \(nan\)$"):
        readable_model_json(_Reading(value=math.nan), "the reading")


def test_a_plain_value_renders_as_json_when_every_number_is_finite():
    assert finite_json({"a": [1, 2.5, None]}, "the reading") == '{"a": [1, 2.5, null]}'


@pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf])
def test_a_plain_value_holding_a_non_finite_float_is_refused_never_rendered(number: float):
    with pytest.raises(NonFiniteNumberError, match=r"^the reading holds a number JSON cannot carry"):
        finite_json({"a": [number]}, "the reading")


def _holding_itself() -> dict:
    value: dict = {}
    value["self"] = value
    return value


def _nested(levels: int) -> list:
    value: list = []
    for _ in range(levels):
        value = [value]
    return value


@pytest.mark.parametrize(
    "make", [_holding_itself, lambda: _nested(100_000), lambda: {"a": object()}], ids=["cycle", "deep", "object"]
)
def test_a_plain_value_with_no_json_is_refused_by_name(make):
    with pytest.raises(UnstorableJsonError, match=r"^the reading has no JSON: "):
        finite_json(make(), "the reading")


def test_a_plain_value_that_reads_back_is_rendered():
    value = {"a": nested_lists(300), "b": "\ud83d"}
    assert json.loads(readable_json(value, "the reading")) == value


def test_a_plain_value_only_its_writer_could_read_back_is_refused_by_name():
    with pytest.raises(UnstorableJsonError, match=r"^the reading cannot be stored and read back: "):
        readable_json(json.loads(deepest_json_array()), "the reading")


def test_a_plain_value_to_read_back_holding_a_non_finite_float_is_refused_as_one():
    with pytest.raises(NonFiniteNumberError, match=r"^the reading holds a number JSON cannot carry \(nan\)$"):
        readable_json({"a": math.nan}, "the reading")
