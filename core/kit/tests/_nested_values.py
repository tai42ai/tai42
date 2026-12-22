"""A value nested a given number of levels deep."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def nested(levels: int, hold: Callable[[Any], Any] = lambda value: [value], innermost: Any = 1) -> Any:
    """``innermost`` inside ``levels`` holders, each made by ``hold``; lists by default."""
    value = innermost
    for _ in range(levels):
        value = hold(value)
    return value


__all__ = ["nested"]
