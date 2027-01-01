"""The values a jq library function carries: the one JSON text two equal values share, and its digest."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_contract.jq_library import FunctionText, canonical_json, digest_of_values


def _function(values: dict[str, Any]) -> FunctionText:
    return FunctionText("f", 0, "def f: $held;", "a text", values=values)


def test_the_json_of_a_value_is_its_sorted_keys_and_its_text_in_utf_8() -> None:
    assert canonical_json({"b": "é", "a": [1, 1.0, True]}) == '{"a":[1,1.0,true],"b":"é"}'.encode()


def test_two_functions_are_equal_where_their_values_have_one_json() -> None:
    assert _function({"held": {"a": 1, "b": 2}}) == _function({"held": {"b": 2, "a": 1}})
    assert _function({"held": 1}) != _function({"held": True})


@pytest.mark.parametrize("value", ["\ud800", {"label": "\ud800"}, {"\udc00": 1}])
def test_a_lone_surrogate_is_a_type_error_naming_the_cause(value: Any) -> None:
    for refused in (lambda: digest_of_values({"held": value}), lambda: _function({"held": value}).values_digest):
        with pytest.raises(TypeError, match=r"^the value is no JSON: .*surrogates not allowed$") as raised:
            refused()
        assert isinstance(raised.value.__cause__, UnicodeEncodeError)


def test_an_object_that_is_no_json_is_a_type_error_naming_the_cause() -> None:
    with pytest.raises(TypeError, match=r"^the value is no JSON: .*set is not JSON serializable$"):
        canonical_json({"held": {1}})
