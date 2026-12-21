"""A value nested a given number of levels deep."""

from __future__ import annotations

from typing import Any


def nested_list(levels: int, innermost: Any = 1) -> Any:
    """``innermost`` inside ``levels`` lists."""
    value = innermost
    for _ in range(levels):
        value = [value]
    return value


def nested_dict(levels: int, innermost: Any = 1) -> Any:
    """``innermost`` inside ``levels`` dicts."""
    value = innermost
    for _ in range(levels):
        value = {"held": value}
    return value


__all__ = ["nested_dict", "nested_list"]
