"""Sorting a list by a key some items lack."""

from __future__ import annotations

import pytest

from tai42_kit.utils.missing_last_sort import sort_missing_last


@pytest.mark.parametrize(("reverse", "expected"), [(False, [1, 2, 3, None, None]), (True, [3, 2, 1, None, None])])
def test_a_missing_key_sorts_last_in_either_direction(reverse, expected):
    keys = [2, None, 3, 1, None]
    assert sort_missing_last(keys, lambda key: key, reverse) == expected


def test_items_missing_the_key_keep_their_order():
    items = [("x", None), ("a", 1), ("y", None)]
    assert sort_missing_last(items, lambda item: item[1], True) == [("a", 1), ("x", None), ("y", None)]
