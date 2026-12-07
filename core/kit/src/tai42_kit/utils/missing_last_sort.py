"""Sorting a list by a key some items lack, with those items last."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

__all__ = ["sort_missing_last"]


def sort_missing_last[T](items: list[T], key: Callable[[T], Any], reverse: bool) -> list[T]:
    """``items`` sorted by ``key``, with every item whose key is ``None`` last in either direction.

    A ``None`` key never takes part in a comparison; items keep their order among equals.
    """
    present = [item for item in items if key(item) is not None]
    missing = [item for item in items if key(item) is None]
    present.sort(key=key, reverse=reverse)
    return present + missing
