"""JSON rendering that refuses a NaN or an infinity rather than rendering it as ``null``."""

from __future__ import annotations

import math
from typing import Any

import pytest
from pydantic import BaseModel

from tai42_skeleton.utils.finite_json import NonFiniteNumberError, finite_model_json, refuse_non_finite_floats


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
    ],
    ids=["scalar", "nested-dict", "list-of-tuple", "set"],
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
