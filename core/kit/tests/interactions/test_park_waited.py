"""The step a run waits for behind a chain key: found by the waiter's pointer, its deadline followed, its questions
named, over two neutral drivers with an index each."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tai42_kit.interactions.park_wait import follow_waited_steps, grow_waiters
from tai42_kit.interactions.park_waited import (
    OpenQuestions,
    WaitedStep,
    open_questions_behind,
    waited_deadline,
    waited_step,
)

from ._park_drivers_support import NeutralDriver
from .test_park_wait import K1, K2, K3, end_of, one, platform, two

__all__ = ["one", "platform", "two"]

_SOON = datetime(2031, 1, 1, tzinfo=UTC)
_LATER = _SOON + timedelta(days=3)


async def _deadlines(driver: NeutralDriver, thread_id: str) -> dict[str, datetime | None]:
    barrier = await driver.index.read_barrier(thread_id, thread_id)
    assert barrier is not None
    return barrier.deadlines


async def test_a_waiters_pointer_names_the_step_that_lists_it_until_that_step_ends(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"], waiter=two.waiter(K1))
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2))
    assert await waited_step(K1) == WaitedStep(one.index, "s", "s")
    assert await waited_step(K2) == WaitedStep(one.index, "s", "s")
    assert await waited_step(K3) is None

    await one.park_again("s", "next", ["q2"], _SOON)
    assert await waited_step(K1) == WaitedStep(one.index, "s", "next")
    assert await waited_step(K2) == WaitedStep(one.index, "s", "next")

    async with one.index.claim("s", "next") as lease:
        await one.index.finalize(lease, member_ids=["q2"], resolution="terminal", value="done")
    assert await waited_step(K1) is None


async def test_the_end_of_a_step_leaves_a_pointer_that_names_another(one: NeutralDriver, two: NeutralDriver) -> None:
    await one.park("s", ["q"], waiter=two.waiter(K1))
    await one.park("t", ["r"], waiter=two.waiter(K1))

    await end_of(one, "s")

    assert await waited_step(K1) == WaitedStep(one.index, "t", "t")


async def test_a_pointer_lives_as_long_as_its_steps_barrier(
    one: NeutralDriver, two: NeutralDriver, fake_redis: Any
) -> None:
    async def lives() -> tuple[int, int]:
        pointer = await fake_redis.ttl(one.index.waited_by_key(K1))
        return pointer, await fake_redis.ttl(one.index.barrier_key("s", "s"))

    await one.park("s", ["q"], waiter=two.waiter(K1))
    pointer, barrier = await lives()
    assert abs(pointer - barrier) <= 1
    await one.index.extend_step("s", "s", 9000)
    pointer, barrier = await lives()
    assert abs(pointer - barrier) <= 1
    assert barrier > 8000
    await one.index.extend_horizon("q", _LATER)
    pointer, barrier = await lives()
    assert abs(pointer - barrier) <= 1
    assert barrier > 9000


async def test_a_park_reads_the_deadline_of_the_step_it_waits_for_in_another_index(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"], deadline=_LATER, waiter=two.waiter(K1))
    await one.park("t", ["r"], waiter=two.waiter(K2))

    assert await waited_deadline(K1, _SOON) == _LATER
    assert await waited_deadline(K2, _SOON) is None
    assert await waited_deadline(K3, _SOON) == _SOON


async def test_a_step_that_parked_again_before_its_waiters_park_is_followed_by_the_waiters_second_read(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("ww", [K2], deadline=_SOON)
    await one.park("s", ["q"], deadline=_SOON, waiter=two.waiter(K1))
    read = await waited_deadline(K1, None)
    await one.park_again("s", "next", ["q2"], _LATER)
    await two.park("w", [K1], deadline=read, waiter=one.waiter(K2))
    assert await _deadlines(two, "w") == {K1: _SOON}

    await follow_waited_steps(two.index, "w", "w")

    assert await _deadlines(two, "w") == {K1: _LATER}
    assert await _deadlines(one, "ww") == {K2: _LATER}


async def test_a_waiter_that_parks_before_its_step_parks_again_is_grown_by_that_park(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"], deadline=_SOON, waiter=two.waiter(K1))
    read = await waited_deadline(K1, None)
    await two.park("w", [K1], deadline=read)
    await follow_waited_steps(two.index, "w", "w")
    assert await _deadlines(two, "w") == {K1: _SOON}

    await one.park_again("s", "next", ["q2"], _LATER)

    assert await _deadlines(two, "w") == {K1: _LATER}


async def test_a_park_on_a_call_whose_step_is_gone_keeps_the_deadline_it_was_given(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"], deadline=_LATER, waiter=two.waiter(K1))
    await end_of(one, "s")
    await two.park("w", [K1], deadline=await waited_deadline(K1, _SOON))

    await follow_waited_steps(two.index, "w", "w")

    assert await _deadlines(two, "w") == {K1: _SOON}


async def test_the_open_questions_behind_a_chained_call_are_named_through_two_indexes_with_their_latest_deadline(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("deep", ["q3", "q4"], deadline=_LATER, waiter=two.waiter(K2))
    await two.park("mid", ["q2", K2], deadline=_SOON, waiter=one.waiter(K1))
    await one.park("top", ["q1", K1, K3], deadline=_SOON)

    assert await open_questions_behind(one.index, "top", "top") == OpenQuestions(
        ("q1", "q2", "q3", "q4"), _LATER, {"q1": "q1", "q2": K1, "q3": K1, "q4": K1}, ("q1",)
    )

    await one.index.buffer("top", "top", "q1", "a")
    await one.index.buffer("deep", "deep", "q3", "a")
    assert await open_questions_behind(one.index, "top", "top") == OpenQuestions(
        ("q2", "q4"), _LATER, {"q2": K1, "q4": K1}, ()
    )

    await one.park_again("deep", "next", ["q5"], None)
    assert await open_questions_behind(one.index, "top", "top") == OpenQuestions(
        ("q2", "q5"), _SOON, {"q2": K1, "q5": K1}, ()
    )
    assert await open_questions_behind(one.index, "gone", "gone") == OpenQuestions((), None, {}, ())


async def test_a_question_is_handed_on_only_where_every_run_on_its_way_hands_it_on(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("deep", ["q3"], waiter=two.waiter(K2))
    await two.park("mid", ["q2", K2], waiter=one.waiter(K1), hands_on=(K2,))
    await one.park("kept", ["q4"], waiter=one.waiter(K3))
    await one.park("top", ["q1", K1, K3], hands_on=(K1,))

    assert (await open_questions_behind(one.index, "top", "top")).handed == ("q1", "q2", "q3")
    assert (await open_questions_behind(two.index, "mid", "mid")).handed == ("q2", "q3")

    await two.park_again("mid", "next", ["q2b", K2], None)
    assert (await open_questions_behind(one.index, "top", "top")).handed == ("q1", "q2b")


async def test_a_run_waited_on_through_two_calls_is_handed_on_where_one_of_them_is(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("held", ["q", "r"], waiter=two.waiter(K1))
    await one.index.buffer("held", "held", "q", "a", waiter=two.waiter(K2))
    await two.park("top", [K1, K2], hands_on=(K2,))

    assert await open_questions_behind(two.index, "top", "top") == OpenQuestions(("r",), None, {"r": K2}, ("r",))


async def test_a_step_hands_on_no_call_it_does_not_wait_for(one: NeutralDriver) -> None:
    with pytest.raises(ValueError, match="hands on"):
        await one.park("s", ["q"], hands_on=(K1,))
    assert await one.index.read_barrier("s", "s") is None


async def test_calls_that_wait_on_each_other_are_walked_once(one: NeutralDriver, two: NeutralDriver) -> None:
    await one.park("a", [K1, "q1"], waiter=two.waiter(K2))
    await two.park("b", [K2, "q2"], waiter=one.waiter(K1))

    assert (await open_questions_behind(one.index, "a", "a")).ids == ("q1", "q2")
    await grow_waiters(one.index, "a", "a", _LATER)
    assert (await _deadlines(one, "a"))[K1] == _LATER
    assert (await _deadlines(two, "b"))[K2] == _LATER


@pytest.mark.parametrize("bounded", [True, False])
async def test_a_followed_deadline_stops_at_the_waiting_drivers_bound(
    one: NeutralDriver, two: NeutralDriver, bounded: bool
) -> None:
    two.bound = _SOON + timedelta(days=1) if bounded else None
    await one.park("s", ["q"], deadline=_LATER, waiter=two.waiter(K1))
    await two.park("w", [K1], deadline=_SOON)

    await follow_waited_steps(two.index, "w", "w")

    assert await _deadlines(two, "w") == {K1: two.bound or _LATER}
