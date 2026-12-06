"""Keyset paging over a Redis sorted set: a member's ``(score, member)`` position and the read after one.

A sorted set orders by score, then equal scores by member, so ``(score, member)`` is a total order
in either direction, and a read after a position never moves when a member is added elsewhere.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from tai42_kit.utils.keyset_paging import MalformedCursorError, pack_cursor, unpack_cursor

from tai42_skeleton.utils.redis_typing import awaited


@dataclass(frozen=True, slots=True)
class SortedSetPosition:
    """A member's place in a sorted set's order."""

    score: float
    member: str

    def follows(self, boundary: SortedSetPosition, *, descending: bool) -> bool:
        """Whether this position lies past ``boundary`` in the set's ascending or descending order."""
        mine, theirs = (self.score, self.member), (boundary.score, boundary.member)
        return mine < theirs if descending else mine > theirs

    def to_token(self) -> str:
        """The position as an opaque page cursor."""
        return pack_cursor(*self.to_parts())

    @classmethod
    def from_token(cls, token: str) -> SortedSetPosition:
        """The position a :meth:`to_token` cursor names; :class:`MalformedCursorError` for any other token."""
        return cls.from_parts(*unpack_cursor(token, 2))

    def to_parts(self) -> tuple[str, str]:
        """The position as the two cursor parts :meth:`from_parts` reads back exactly."""
        return repr(self.score), self.member

    @classmethod
    def from_parts(cls, score: str, member: str) -> SortedSetPosition:
        """The position two cursor parts name; :class:`MalformedCursorError` for any other pair."""
        try:
            value = float(score)
        except ValueError:
            raise MalformedCursorError("the cursor is malformed") from None
        if not math.isfinite(value) or not member:
            raise MalformedCursorError("the cursor is malformed")
        return cls(score=value, member=member)


def past_position(after: SortedSetPosition | None, *, descending: bool) -> Callable[[SortedSetPosition], bool] | None:
    """The test a position past ``after`` passes in the given order; ``None`` on a first page, which has no cursor."""
    if after is None:
        return None
    return lambda position: position.follows(after, descending=descending)


def _text(member: str | bytes) -> str:
    return member.decode() if isinstance(member, bytes) else member


async def members_after(
    r: Any, key: str, after: SortedSetPosition | None, count: int, *, descending: bool
) -> list[SortedSetPosition]:
    """Up to ``count`` members of ``key`` in its order, past ``after`` (from the first without one).

    The read starts at the cursor's score and steps over the members at that score on its near side.
    """
    if after is None:
        read = r.zrevrange if descending else r.zrange
        window = await awaited(read(key, 0, count - 1, withscores=True))
        return [SortedSetPosition(score=float(score), member=_text(member)) for member, score in window]
    found: list[SortedSetPosition] = []
    # One more than ``count``: the cursor's own member, still in the set, is the window's first.
    size = count + 1
    start = 0
    while len(found) < count:
        if descending:
            window = await awaited(r.zrevrangebyscore(key, after.score, "-inf", start=start, num=size, withscores=True))
        else:
            window = await awaited(r.zrangebyscore(key, after.score, "+inf", start=start, num=size, withscores=True))
        positions = (SortedSetPosition(score=float(score), member=_text(member)) for member, score in window)
        found += [position for position in positions if position.follows(after, descending=descending)]
        if len(window) < size:
            break
        start += size
    return found[:count]
