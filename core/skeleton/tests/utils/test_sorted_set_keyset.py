"""Keyset reads over a sorted set: either order, across equal scores, and the cursor parts' round trip."""

from __future__ import annotations

import pytest
from fakeredis import aioredis
from tai42_kit.utils.keyset_paging import MalformedCursorError, pack_cursor

from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition, members_after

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


def test_the_cursor_parts_round_trip_a_score_exactly() -> None:
    position = SortedSetPosition(score=1733480000.1234567, member="run-1")
    assert SortedSetPosition.from_parts(*position.to_parts()) == position


@pytest.mark.parametrize(("score", "member"), [("x", "m"), ("nan", "m"), ("inf", "m"), ("1.0", "")])
def test_malformed_cursor_parts_are_refused(score: str, member: str) -> None:
    with pytest.raises(MalformedCursorError):
        SortedSetPosition.from_token(pack_cursor(score, member))
