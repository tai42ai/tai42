"""A step's end lands only against the consumer fields its caller read, and alone or with the step that replaces it."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.interactions.park_index import (
    BarrierFieldsUnreadError,
    FieldsRead,
    LeaseLostError,
    ParkIndex,
    ReplacedStep,
    ResolutionRecord,
)

from ._park_support import THREAD, park, stored

LINK = "link:"


@pytest.fixture
def index(make_index: Any) -> ParkIndex:
    return make_index("probe:park")


async def test_a_field_written_after_the_read_refuses_the_end_until_it_is_named(
    index: ParkIndex, fake_redis: Any
) -> None:
    await park(index, "s", "a", fields={"link:first": "1"})
    async with index.claim(THREAD, "s") as lease:
        assert await index.set_barrier_fields(THREAD, "s", {"link:late": "2"})
        before = await stored(fake_redis)

        with pytest.raises(BarrierFieldsUnreadError) as refused:
            await index.finalize(
                lease,
                member_ids=["a"],
                resolution="terminal",
                value=1,
                fields_read=FieldsRead(LINK, frozenset({"link:first"})),
            )
        assert (refused.value.thread_id, refused.value.step) == (THREAD, "s")
        assert await stored(fake_redis) == before
        assert await lease.holds()

        await index.finalize(
            lease,
            member_ids=["a"],
            resolution="terminal",
            value=1,
            fields_read=FieldsRead(LINK, frozenset({"link:first", "link:late"})),
        )
    assert await index.read_barrier(THREAD, "s") is None
    assert await index.read_resolution(THREAD, "s") == ResolutionRecord(THREAD, "s", resolution="terminal", value=1)


async def test_an_end_that_read_no_field_is_refused_by_the_first_one(index: ParkIndex) -> None:
    await park(index, "s", "a", fields={"link:first": "1"})
    async with index.claim(THREAD, "s") as lease:
        with pytest.raises(BarrierFieldsUnreadError):
            await index.finalize(
                lease,
                member_ids=["a"],
                resolution="terminal",
                value=1,
                fields_read=FieldsRead(LINK, frozenset()),
            )


async def test_a_field_under_another_prefix_refuses_nothing(index: ParkIndex) -> None:
    await park(index, "s", "a", fields={"owner": "probe"})
    async with index.claim(THREAD, "s") as lease:
        await index.buffer(THREAD, "s", "a", "answered")
        await index.finalize(
            lease, member_ids=["a"], resolution="terminal", value=1, fields_read=FieldsRead(LINK, frozenset())
        )
    assert await index.read_barrier(THREAD, "s") is None


async def test_a_lost_lease_is_told_before_an_unread_field(index: ParkIndex, fake_redis: Any) -> None:
    await park(index, "s", "a", fields={"link:late": "1"})
    async with index.claim(THREAD, "s") as lease:
        await fake_redis.set(index.lease_key(THREAD, "s"), "another-worker")
        replaced = ReplacedStep(lease, ["a"], 1, FieldsRead(LINK, frozenset()))
        before = await stored(fake_redis)
        with pytest.raises(LeaseLostError):
            await index.finalize(
                lease,
                member_ids=["a"],
                resolution="terminal",
                value=1,
                fields_read=replaced.fields_read,
            )
        with pytest.raises(LeaseLostError):
            await park(index, "next", "b", replaces=replaced)
        assert await stored(fake_redis) == before


@pytest.mark.parametrize("prefix", ["e", "expected", "dead", "o", "output:", "output:a"])
async def test_an_end_depends_on_the_consumers_fields_alone(index: ParkIndex, prefix: str) -> None:
    await park(index, "s", "a")
    await index.buffer(THREAD, "s", "a", "answered")
    async with index.claim(THREAD, "s") as lease:
        with pytest.raises(ValueError, match="barrier field"):
            await index.finalize(
                lease,
                member_ids=["a"],
                resolution="terminal",
                value=1,
                fields_read=FieldsRead(prefix, frozenset()),
            )


async def test_an_end_that_read_every_consumer_field_is_refused_by_one_written_since(index: ParkIndex) -> None:
    await park(index, "s", "a", fields={"note": "1"})
    await index.buffer(THREAD, "s", "a", "answered")
    async with index.claim(THREAD, "s") as lease:
        barrier = await index.read_barrier(THREAD, "s")
        assert barrier is not None
        assert barrier.fields_read() == FieldsRead("", frozenset({"note"}))
        assert await index.set_barrier_fields(THREAD, "s", {"late": "2"})
        with pytest.raises(BarrierFieldsUnreadError):
            await index.finalize(
                lease, member_ids=["a"], resolution="terminal", value=1, fields_read=barrier.fields_read()
            )
        again = await index.read_barrier(THREAD, "s")
        assert again is not None
        await index.finalize(lease, member_ids=["a"], resolution="terminal", value=1, fields_read=again.fields_read())
    assert await index.read_barrier(THREAD, "s") is None


async def test_an_end_under_a_lease_known_to_be_lost_is_refused_while_its_key_still_stands(
    index: ParkIndex, fake_redis: Any
) -> None:
    await park(index, "s", "a")
    async with index.claim(THREAD, "s") as lease:
        lease.lost = True
        before = await stored(fake_redis)
        with pytest.raises(LeaseLostError):
            await index.finalize(lease, member_ids=["a"], resolution="terminal", value=1)
        assert await stored(fake_redis) == before
        assert await lease.holds()


async def test_a_replace_ends_the_old_step_suspended_and_parks_the_new_one(index: ParkIndex, fake_redis: Any) -> None:
    await park(index, "old", "a", fields={"link:first": "1"})
    lease = await index.claim(THREAD, "old").acquire()
    replaced = ReplacedStep(lease, ["a"], {"parked": "next"}, FieldsRead(LINK, frozenset({"link:first"})))

    await park(index, "next", "b", fields={"link:first": "1"}, replaces=replaced)

    assert lease.consumed
    assert await index.live_steps(THREAD) == ["next"]
    entry = await index.read_entry("a")
    assert entry is not None
    assert index.tombstone_coordinates(entry) == (THREAD, "old")
    assert await index.read_resolution(THREAD, "old") == ResolutionRecord(
        THREAD, "old", resolution="suspended", value={"parked": "next"}
    )
    assert await index.run_resolutions(THREAD) == {"old": ["a"]}
    assert await fake_redis.exists(index.lease_key(THREAD, "old")) == 0
    new_entry = await index.read_entry("b")
    assert new_entry is not None
    assert (index.tombstone_kind(new_entry), new_entry["asked"]) == ("live", "b")
    barrier = await index.read_barrier(THREAD, "next")
    assert barrier is not None
    assert (barrier.expected, barrier.fields) == ({"b": None}, {"link:first": "1"})
    assert 990 < await fake_redis.ttl(index.entry_key("b")) <= 1000
    assert 1990 < await fake_redis.ttl(index.barrier_key(THREAD, "next")) <= 2000


async def test_a_replaced_step_leaves_its_threads_live_set(index: ParkIndex, fake_redis: Any) -> None:
    await park(index, "old", "a")
    lease = await index.claim(THREAD, "old").acquire()
    await park(index, "next", "b", replaces=ReplacedStep(lease, ["a"], 1))
    assert await fake_redis.smembers(index.live_set_key(THREAD)) == {"next"}


async def test_a_replace_by_the_same_step_id_clears_the_old_step_first(index: ParkIndex, fake_redis: Any) -> None:
    await park(index, "s", "a", fields={"link:first": "1", "owner": "probe"})
    lease = await index.claim(THREAD, "s").acquire()
    await index.buffer(THREAD, "s", "a", "answered")

    await park(index, "s", "a", fields={"link:second": "2"}, replaces=ReplacedStep(lease, ["a"], "again"))

    entry = await index.read_entry("a")
    assert entry is not None
    assert index.tombstone_kind(entry) == "live"
    barrier = await index.read_barrier(THREAD, "s")
    assert barrier is not None
    assert (barrier.outputs, barrier.fields) == ({}, {"link:second": "2"})
    assert await index.live_steps(THREAD) == ["s"]
    assert await index.read_resolution(THREAD, "s") == ResolutionRecord(
        THREAD, "s", resolution="suspended", value="again"
    )
    async with index.claim(THREAD, "s") as next_drive:
        await index.finalize(next_drive, member_ids=["a"], resolution="terminal", value="ended")
    assert await index.read_resolution(THREAD, "s") == ResolutionRecord(
        THREAD, "s", resolution="terminal", value="ended"
    )


@pytest.mark.parametrize("step", ["old", "next"])
async def test_a_refused_replace_writes_nothing_and_lands_once_it_names_the_field(
    index: ParkIndex, fake_redis: Any, step: str
) -> None:
    await park(index, "old", "a")
    async with index.claim(THREAD, "old") as lease:
        assert await index.set_barrier_fields(THREAD, "old", {"link:late": "1"})
        before = await stored(fake_redis)

        with pytest.raises(BarrierFieldsUnreadError):
            await park(index, step, "b", replaces=ReplacedStep(lease, ["a"], 1, FieldsRead(LINK, frozenset())))
        assert await stored(fake_redis) == before
        assert await lease.holds()

        named = FieldsRead(LINK, frozenset({"link:late"}))
        await park(index, step, "b", fields={"link:late": "1"}, replaces=ReplacedStep(lease, ["a"], 1, named))
    assert await index.live_steps(THREAD) == [step]
    assert await index.read_entry("b") is not None


async def test_a_replace_under_another_indexs_lease_is_refused(index: ParkIndex, make_index: Any) -> None:
    other = make_index("other:park")
    await park(other, "s", "a")
    async with other.claim(THREAD, "s") as lease:
        with pytest.raises(ValueError, match="claimed on this park index"):
            await park(index, "next", "b", replaces=ReplacedStep(lease, ["a"], 1))
    assert await index.read_entry("b") is None
