"""``read_string_list``: the shapes a list setting is given in, and the ones it refuses."""

from __future__ import annotations

import re

import pytest

from tai42_kit.settings import read_string_list


@pytest.mark.parametrize(
    "value",
    [
        pytest.param([" a ", "", "b"], id="list"),
        pytest.param(' [" a ", "", "b"] ', id="json-list"),
        pytest.param(" a ,, b , ", id="comma-separated"),
    ],
)
def test_the_items_are_stripped_and_the_empty_ones_dropped(value: object):
    assert read_string_list(value) == ["a", "b"]


def test_one_item_and_no_item():
    assert read_string_list("a") == ["a"]
    assert read_string_list(" ") == []


@pytest.mark.parametrize(
    ("value", "given"),
    [(42, "42"), (None, "None"), ({"a": 1}, "{'a': 1}"), (["a", 1], "1"), ('["a", ["b"]]', "['b']")],
)
def test_another_shape_and_an_item_that_is_no_string_are_refused_naming_it_alone(value: object, given: str):
    text = f"must be a comma-separated string or a list of strings, got {given}"
    with pytest.raises(ValueError, match=f"^{re.escape(text)}$"):
        read_string_list(value)


def test_malformed_json_is_refused():
    with pytest.raises(ValueError, match="Expecting value"):
        read_string_list("[not json")
