"""A waiting-outcome record's stored fields."""

from __future__ import annotations

import pytest

from tai42_skeleton.interactions.store import records
from tai42_skeleton.utils.finite_json import NonFiniteNumberError


def _mapping(result: object) -> dict[str, str]:
    return records._outcome_mapping("cmp-1", "finished", result, {}, 1, "int-1", None)


def test_an_outcome_result_is_stored_as_json() -> None:
    assert _mapping({"value": 2.5})["result"] == '{"value": 2.5}'


def test_an_outcome_result_holding_a_non_finite_float_is_refused() -> None:
    with pytest.raises(NonFiniteNumberError, match=r"^the outcome of run 'cmp-1' holds a number JSON cannot carry"):
        _mapping({"value": float("-inf")})
