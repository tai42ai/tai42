"""The reducer a delta channel folds its writes with: each write's items appended in order."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def extend_with_writes(state: list[Any], writes: Sequence[list[Any]]) -> list[Any]:
    out = list(state)
    for write in writes:
        out.extend(write)
    return out
