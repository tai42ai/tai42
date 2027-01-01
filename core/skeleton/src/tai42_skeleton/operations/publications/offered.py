"""The one seam of the publications' operations: each refuses while publishing is off, as a route and as a tool."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.publications.publishing_read import require_publishing


def _refused_while_off(act: Callable[..., Awaitable[object]]) -> Callable[..., Awaitable[object]]:
    @wraps(act)
    async def offered(*args: Any, **kwargs: Any) -> object:
        require_publishing()
        return await act(*args, **kwargs)

    return offered


def offer_while_publishing(*operations: Callable[..., Awaitable[object]]) -> None:
    """Have the record of each of ``operations``, which its route and its tool run, ask first that publishing is on."""
    for declared in operations:
        record = operation_metadata_of(declared)
        record.func = _refused_while_off(record.func)


__all__ = ["offer_while_publishing"]
