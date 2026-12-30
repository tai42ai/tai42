"""A park writes consumer fields onto other steps' barriers in its own write, or writes nothing."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tai42_kit.interactions.park_index import (
    BarrierFieldsUnreadError,
    BarrierNotFoundError,
    FieldsRead,
    LeaseLostError,
    ParkIndex,
    ReplacedStep,
    StepFields,
)

from ._park_support import THREAD, park, stored

OTHER = "thread-2"

# The step a park replaces, and the one it parks: a fresh park replaces none.
PARKS = [(None, "new"), ("old", "new"), ("old", "old")]


@pytest.fixture
def index(make_index: Any) -> ParkIndex:
    return make_index("probe:park")


def _on(step: str, *, must_stand: bool, fields: dict[str, str] | None = None) -> StepFields:
    return StepFields(OTHER, step, fields or {f"link:{step}": "1"}, must_stand=must_stand)


async def _park_other(index: ParkIndex, step: str, *, barrier_ttl: int = 3000) -> None:
    await index.persist(
        thread_id=OTHER,
        step=step,
        entries={},
        expected={step: None},
        deadlines={step: None},
        barrier_fields={"owner": "probe"},
        entry_ttl={},
        barrier_ttl=barrier_ttl,
    )


async def _fields(index: ParkIndex, step: str) -> dict[str, str]:
    barrier = await index.read_barrier(OTHER, step)
    assert barrier is not None
    return dict(barrier.fields)


@contextlib.asynccontextmanager
async def _replacing(index: ParkIndex, step: str | None) -> AsyncIterator[ReplacedStep | None]:
    if step is None:
        yield None
        return
    await park(index, step, "a", fields={"link:first": "1"})
    async with index.claim(THREAD, step) as lease:
        yield ReplacedStep(lease, ["a"], "parked again", FieldsRead("link:", frozenset({"link:first"})))


@pytest.mark.parametrize(("old", "new"), PARKS)
async def test_a_park_that_depends_on_a_gone_step_writes_nothing(
    index: ParkIndex, fake_redis: Any, old: str | None, new: str
) -> None:
    await _park_other(index, "first")
    await _park_other(index, "last")
    others = [_on("first", must_stand=True), _on("gone", must_stand=True), _on("last", must_stand=False)]
    async with _replacing(index, old) as replaced:
        before = await stored(fake_redis)

        with pytest.raises(BarrierNotFoundError) as refused:
            await park(index, new, "b", replaces=replaced, other_steps=others)

        assert (refused.value.thread_id, refused.value.step) == (OTHER, "gone")
        assert await stored(fake_redis) == before
        assert replaced is None or await replaced.lease.holds()

        await park(index, new, "b", replaces=replaced, other_steps=[others[0], others[2]])
    assert await index.live_steps(THREAD) == [new]


@pytest.mark.parametrize(("entry_ttl", "barrier_ttl"), [(0, 2000), (-5, 2000), (1000, 0), (1000, -5)])
@pytest.mark.parametrize(("old", "new"), PARKS)
async def test_a_park_given_a_lifetime_under_one_second_writes_nothing(
    index: ParkIndex, fake_redis: Any, old: str | None, new: str, entry_ttl: int, barrier_ttl: int
) -> None:
    await _park_other(index, "first")
    others = [_on("first", must_stand=True)]
    async with _replacing(index, old) as replaced:
        before = await stored(fake_redis)

        with pytest.raises(ValueError, match="under one second"):
            await park(
                index,
                new,
                "b",
                replaces=replaced,
                other_steps=others,
                entry_ttl=entry_ttl,
                barrier_ttl=barrier_ttl,
            )

        assert await stored(fake_redis) == before
        assert replaced is None or await replaced.lease.holds()


@pytest.mark.parametrize(("old", "new"), PARKS)
async def test_a_park_writes_onto_each_step_that_stands_and_creates_none(
    index: ParkIndex, fake_redis: Any, old: str | None, new: str
) -> None:
    await _park_other(index, "first")
    await _park_other(index, "last")
    expires = {step: await fake_redis.pexpiretime(index.barrier_key(OTHER, step)) for step in ("first", "last")}
    others = [_on("first", must_stand=True), _on("gone", must_stand=False), _on("last", must_stand=False)]
    async with _replacing(index, old) as replaced:
        await park(index, new, "b", fields={"link:second": "2"}, replaces=replaced, other_steps=others)

    assert await _fields(index, "first") == {"owner": "probe", "link:first": "1"}
    assert await _fields(index, "last") == {"owner": "probe", "link:last": "1"}
    assert await index.read_barrier(OTHER, "gone") is None
    assert expires == {step: await fake_redis.pexpiretime(index.barrier_key(OTHER, step)) for step in expires}
    barrier = await index.read_barrier(THREAD, new)
    assert barrier is not None
    assert (barrier.expected, barrier.fields) == ({"b": None}, {"link:second": "2"})
    assert await index.live_steps(THREAD) == [new]
    entry = await index.read_entry("b")
    assert entry is not None
    assert entry["asked"] == "b"


@pytest.mark.parametrize(("old", "new"), PARKS)
async def test_a_park_lives_at_least_as_long_as_every_step_it_depends_on(
    index: ParkIndex, fake_redis: Any, old: str | None, new: str
) -> None:
    await _park_other(index, "shorter")
    await _park_other(index, "longest")
    await fake_redis.pexpire(index.barrier_key(OTHER, "longest"), 5_000_400)
    await _park_other(index, "between", barrier_ttl=4000)
    await _park_other(index, "not depended on", barrier_ttl=9000)
    others = [_on(step, must_stand=True) for step in ("shorter", "longest", "between")]
    others.append(_on("not depended on", must_stand=False))
    async with _replacing(index, old) as replaced:
        await park(index, new, "b", replaces=replaced, other_steps=others, entry_ttl=1000, barrier_ttl=2000)

    longest = await fake_redis.pexpiretime(index.barrier_key(OTHER, "longest"))
    for key in (index.barrier_key(THREAD, new), index.live_set_key(THREAD)):
        assert longest <= await fake_redis.pexpiretime(key) <= longest + 1000
    assert await fake_redis.ttl(index.entry_key("b")) <= 1000


@pytest.mark.parametrize(("old", "new"), PARKS)
async def test_a_park_that_outlives_the_steps_it_depends_on_keeps_the_life_it_is_given(
    index: ParkIndex, fake_redis: Any, old: str | None, new: str
) -> None:
    await _park_other(index, "shorter")
    async with _replacing(index, old) as replaced:
        await park(index, new, "b", replaces=replaced, other_steps=[_on("shorter", must_stand=True)], barrier_ttl=6000)

    for key in (index.barrier_key(THREAD, new), index.live_set_key(THREAD)):
        assert 5990 <= await fake_redis.ttl(key) <= 6000
    assert await fake_redis.ttl(index.barrier_key(OTHER, "shorter")) <= 3000


async def test_a_lost_lease_then_an_unread_field_are_told_before_a_gone_step(index: ParkIndex, fake_redis: Any) -> None:
    gone = [_on("gone", must_stand=True)]
    async with _replacing(index, "old") as replaced:
        assert replaced is not None
        assert await index.set_barrier_fields(THREAD, "old", {"link:late": "2"})
        with pytest.raises(BarrierFieldsUnreadError):
            await park(index, "new", "b", replaces=replaced, other_steps=gone)
        await fake_redis.set(index.lease_key(THREAD, "old"), "another-worker")
        with pytest.raises(LeaseLostError):
            await park(index, "new", "b", replaces=replaced, other_steps=gone)


@pytest.mark.parametrize("name", ["expected", "deadlines", "output:a", ""])
async def test_a_field_the_index_owns_or_that_has_no_name_is_refused_on_another_step(
    index: ParkIndex, fake_redis: Any, name: str
) -> None:
    await _park_other(index, "first")
    before = await stored(fake_redis)
    with pytest.raises(ValueError, match=r"owned by the park index|needs a name"):
        await park(index, "new", "b", other_steps=[_on("first", must_stand=True, fields={name: "{}"})])
    assert await stored(fake_redis) == before


@pytest.mark.parametrize("step", ["old", "new"])
async def test_the_steps_the_park_itself_writes_are_no_other_steps(
    index: ParkIndex, fake_redis: Any, step: str
) -> None:
    async with _replacing(index, "old") as replaced:
        before = await stored(fake_redis)
        own = StepFields(THREAD, step, {"link:own": "1"}, must_stand=False)
        with pytest.raises(ValueError, match="writes itself"):
            await park(index, "new", "b", replaces=replaced, other_steps=[own])
        assert await stored(fake_redis) == before


async def test_a_field_written_onto_another_step_lands_unchanged(index: ParkIndex) -> None:
    await _park_other(index, "first")
    fields = {
        'link:"é"': '{"said": "it\'s \\"quoted\\" \\\\ and / slashed"}',
        "link:text": "שלום 日本 \U0001f600\n\t\x00 %s",
        "link:empty": "",
        "link:number": "12345678901234567890",
    }
    await park(index, "new", "b", other_steps=[_on("first", must_stand=True, fields=fields)])
    assert await _fields(index, "first") == {"owner": "probe", **fields}


@pytest.mark.parametrize("new", ["new", "old"])
async def test_a_step_parked_over_one_whose_drive_began_has_not_begun(index: ParkIndex, new: str) -> None:
    async with _replacing(index, "old") as replaced:
        assert replaced is not None
        await replaced.lease.begin()
        await park(index, new, "b", replaces=replaced)

    async with index.claim(THREAD, new) as lease:
        await lease.begin()
        assert lease.begun
