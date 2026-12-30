"""Keyset paging over a Redis sorted set: a member's ``(score, member)`` position and the read after one.

A sorted set orders by score, then equal scores by member, so ``(score, member)`` is a total order
in either direction, and a read after a position never moves when a member is added elsewhere.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

from tai42_kit.utils.keyset_paging import decode_cursor, pack_cursor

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
        return decode_cursor(token, 2, cls.from_parts)

    def to_parts(self) -> tuple[str, str]:
        """The position as the two cursor parts :meth:`from_parts` reads back exactly."""
        return repr(self.score), self.member

    @classmethod
    def from_parts(cls, score: str, member: str) -> SortedSetPosition:
        """The position two cursor parts name; ``ValueError`` for any other pair."""
        value = float(score)
        if not math.isfinite(value) or not member:
            raise ValueError(f"no sorted-set position: score {score!r}, member {member!r}")
        return cls(score=value, member=member)


def _text(member: str | bytes) -> str:
    return member.decode() if isinstance(member, bytes) else member


def _positions(window: list[tuple[str | bytes, float]]) -> list[SortedSetPosition]:
    return [SortedSetPosition(score=float(score), member=_text(member)) for member, score in window]


def _read_at_score(target: Any, key: str, score: float, *, descending: bool) -> Any:
    read = target.zrevrangebyscore if descending else target.zrangebyscore
    return read(key, score, score, withscores=True)


def _read_past_score(target: Any, key: str, score: float, count: int, *, descending: bool) -> Any:
    read = target.zrevrangebyscore if descending else target.zrangebyscore
    return read(key, f"({score!r}", "-inf" if descending else "+inf", start=0, num=count, withscores=True)


async def members_after(
    r: Any, key: str, after: SortedSetPosition | float | None, count: int, *, descending: bool
) -> list[SortedSetPosition]:
    """Up to ``count`` members of ``key`` in its order past ``after``, from the first without one.

    ``after`` is a member's position, or a score all of whose members lie behind the read. Past a
    position the read is two score ranges, never a rank window, because a rank inside a live range
    moves when a member is written or removed there: the members tied at the position's score that
    follow it, then the members strictly past that score.
    """
    if after is None:
        read = r.zrevrange if descending else r.zrange
        return _positions(await awaited(read(key, 0, count - 1, withscores=True)))
    if not isinstance(after, SortedSetPosition):
        return _positions(await awaited(_read_past_score(r, key, after, count, descending=descending)))
    pipe = r.pipeline(transaction=False)
    _read_at_score(pipe, key, after.score, descending=descending)
    _read_past_score(pipe, key, after.score, count, descending=descending)
    tied, beyond = await awaited(pipe.execute())
    remainder = [position for position in _positions(tied) if position.follows(after, descending=descending)]
    return (remainder + _positions(beyond))[:count]


async def walk_members(
    r: Any, key: str, *, descending: bool, window: int, after: SortedSetPosition | float | None = None
) -> AsyncIterator[SortedSetPosition]:
    """Every member of ``key`` past ``after`` (a position or a score), ``window`` at a time, each window past the last.

    A member added or removed between two windows neither repeats nor hides another, as a read by rank would.
    """
    while True:
        read = await members_after(r, key, after, window, descending=descending)
        for position in read:
            yield position
        if len(read) < window:
            return
        after = read[-1]


async def walk_merged(
    r: Any, keys: Sequence[str], *, descending: bool, window: int, after: SortedSetPosition | None = None
) -> AsyncIterator[SortedSetPosition]:
    """Every member of ``keys`` past ``after``, merged into one ``(score, member)`` order.

    Each key is read by :func:`walk_members`, ``window`` members at a time.
    """
    walks = [walk_members(r, key, descending=descending, window=window, after=after) for key in keys]
    heads = [(head, walk) for walk in walks if (head := await anext(walk, None)) is not None]
    first = max if descending else min
    while heads:
        at = first(range(len(heads)), key=lambda index: (heads[index][0].score, heads[index][0].member))
        position, walk = heads[at]
        yield position
        following = await anext(walk, None)
        if following is None:
            del heads[at]
        else:
            heads[at] = (following, walk)
