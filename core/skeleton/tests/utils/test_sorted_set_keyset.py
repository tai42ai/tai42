"""Keyset reads over a sorted set: either order, across equal scores, and the cursor parts' round trip."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fakeredis import aioredis
from tai42_kit.utils.keyset_paging import MalformedCursorError, pack_cursor

from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition, members_after, walk_merged

from .._fakes.command_pipeline import CommandPipeline

_SCORES = {"a": 1.0, "b": 2.0, "c": 2.0, "d": 2.0, "e": 3.5}


@pytest.fixture
async def redis():
    client = aioredis.FakeRedis(decode_responses=True)
    await client.zadd("k", _SCORES)
    yield client
    await client.aclose()


async def _walk(redis, *, count: int, descending: bool) -> list[str]:
    seen: list[str] = []
    after = None
    while True:
        page = await members_after(redis, "k", after, count, descending=descending)
        seen += [position.member for position in page]
        if len(page) < count:
            return seen
        after = page[-1]


@pytest.mark.parametrize("count", [1, 2, 5])
async def test_a_walk_lists_every_member_once_in_order(redis, count: int) -> None:
    assert await _walk(redis, count=count, descending=False) == ["a", "b", "c", "d", "e"]
    assert await _walk(redis, count=count, descending=True) == ["e", "d", "c", "b", "a"]


async def test_a_member_added_ahead_of_the_cursor_moves_no_later_page(redis) -> None:
    first = await members_after(redis, "k", None, 2, descending=True)
    await redis.zadd("k", {"z": 9.0})
    second = await members_after(redis, "k", first[-1], 2, descending=True)
    assert [p.member for p in first] == ["e", "d"]
    assert [p.member for p in second] == ["c", "b"]


async def test_a_read_past_a_removed_cursor_member_goes_on_from_its_place(redis) -> None:
    await redis.zrem("k", "c")
    after = SortedSetPosition(score=2.0, member="c")
    assert [p.member for p in await members_after(redis, "k", after, 5, descending=False)] == ["d", "e"]


@pytest.mark.parametrize("window", [1, 2, 5])
@pytest.mark.parametrize("descending", [False, True])
async def test_a_merged_walk_lists_every_keys_members_in_one_order(redis, window: int, descending: bool) -> None:
    await redis.zadd("other", {"bb": 2.0, "f": 9.0})
    in_order = ["a", "b", "bb", "c", "d", "e", "f"]
    after = SortedSetPosition(score=2.0, member="bb")

    async def walk(after: SortedSetPosition | None) -> list[str]:
        keys = ["k", "other", "missing"]
        return [p.member async for p in walk_merged(redis, keys, descending=descending, window=window, after=after)]

    assert await walk(None) == (in_order[::-1] if descending else in_order)
    assert await walk(after) == (["b", "a"] if descending else ["c", "d", "e", "f"])


class _WriteBetweenReads(aioredis.FakeRedis):
    """A client on which another client's write lands once, just before the page's second range read.

    Its pipeline runs each queued command on its own, in order, as the server may interleave a
    non-transactional pipeline with another client's commands.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.between: Callable[[], Awaitable[Any]] | None = None
        self._range_reads = 0

    async def _range_read(self, command: str, *args: Any, **kwargs: Any) -> Any:
        self._range_reads += 1
        if self._range_reads == 2 and self.between is not None:
            await self.between()
        return await getattr(super(), command)(*args, **kwargs)

    async def zrangebyscore(self, *args: Any, **kwargs: Any) -> Any:
        return await self._range_read("zrangebyscore", *args, **kwargs)

    async def zrevrangebyscore(self, *args: Any, **kwargs: Any) -> Any:
        return await self._range_read("zrevrangebyscore", *args, **kwargs)

    def pipeline(self, transaction: bool = True, shard_hint: Any = None) -> CommandPipeline:
        return CommandPipeline(self)


@pytest.fixture
async def tied():
    """``d, c, b, a`` tied at 1.0, then ``x5 … x2`` below; a page that ended at ``b``, inside the tie."""
    client = _WriteBetweenReads(decode_responses=True)
    await client.zadd("k", {"d": 1.0, "c": 1.0, "b": 1.0, "a": 1.0, "x5": 0.5, "x4": 0.4, "x3": 0.3, "x2": 0.2})
    yield client
    await client.aclose()


_INSIDE_THE_TIE = SortedSetPosition(score=1.0, member="b")


async def test_a_tied_member_written_on_the_near_side_during_a_page_repeats_no_member(tied) -> None:
    tied.between = lambda: tied.zadd("k", {"e": 1.0})
    page = await members_after(tied, "k", _INSIDE_THE_TIE, 3, descending=True)
    assert [p.member for p in page] == ["a", "x5", "x4"]


async def test_a_near_side_member_removed_during_a_page_skips_no_member(tied) -> None:
    tied.between = lambda: tied.zrem("k", "d")
    page = await members_after(tied, "k", _INSIDE_THE_TIE, 3, descending=True)
    assert [p.member for p in page] == ["a", "x5", "x4"]


def test_the_cursor_parts_round_trip_a_score_exactly() -> None:
    position = SortedSetPosition(score=1733480000.1234567, member="run-1")
    assert SortedSetPosition.from_parts(*position.to_parts()) == position


@pytest.mark.parametrize(("score", "member"), [("x", "m"), ("nan", "m"), ("inf", "m"), ("1.0", "")])
def test_malformed_cursor_parts_are_refused(score: str, member: str) -> None:
    with pytest.raises(MalformedCursorError):
        SortedSetPosition.from_token(pack_cursor(score, member))
