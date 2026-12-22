"""The counts a person's counted limits are measured against, each registered by the owner of the counted things.

A counted limit's count is its owner's concern — the sessions not closed, the agent templates
owned — so the owner registers how it counts, over a person's principals, and the limits read
it without knowing the counted kind.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Final, Literal

from tai42_skeleton.operations.errors import OperationFailedError

#: The limits whose figure is a count of things a person holds.
CountedLimit = Literal["max_open_sessions", "max_agents"]

#: How a counted limit's things are counted over a person's principal ids.
UsageCount = Callable[[Sequence[str]], Awaitable[int]]

_COUNTS: Final[dict[CountedLimit, UsageCount]] = {}


def register_usage_count(limit: CountedLimit, count: UsageCount) -> None:
    """Register ``count`` as how ``limit``'s things are counted; a module re-import re-binds it."""
    _COUNTS[limit] = count


async def usage_of(limit: CountedLimit, principal_ids: Sequence[str]) -> int:
    """How many of ``limit``'s things ``principal_ids`` hold, by the registered count.

    A limit no module registered a count for raises, never answers a count it did not make.
    """
    count = _COUNTS.get(limit)
    if count is None:
        raise OperationFailedError(f"no count of {limit} is registered")
    return await count(principal_ids)


__all__ = ["CountedLimit", "UsageCount", "register_usage_count", "usage_of"]
