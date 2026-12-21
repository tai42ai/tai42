"""A step aborted while it waits on other runs: each is waited on by one run less, and ends where nobody is left."""

from __future__ import annotations

import asyncio

import pytest

from tai42_kit.interactions.park_wait import give_up, kill

from ._park_drivers_support import NeutralDriver, Platform
from .test_park_wait import K1, K2, K3, K4, _failure, one, platform, two


async def _abort(key: str) -> None:
    await kill(key, "aborted", continuation_tool=None, run_delivery_id=None)


async def _resolution(driver: NeutralDriver, step: str) -> str | None:
    record = await driver.index.read_resolution(step, step)
    return None if record is None else record.resolution


async def test_a_run_the_aborted_step_alone_waited_on_ends_with_its_question(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", ["q"], waiter=two.waiter(K1), under=K1)

    await _abort(K1)

    assert (two.ended, one.ended) == ([("a", "aborted")], [("b", "aborted")])
    assert platform.aborted == [("q", "aborted")]
    assert (await _resolution(two, "a"), await _resolution(one, "b")) == ("aborted", "aborted")
    assert (platform.fired, platform.delivered) == ([], [])


async def test_a_run_parked_on_a_call_alone_ends_with_nothing_of_the_platforms_to_revoke(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", [K2], waiter=two.waiter(K1), under=K1)

    await _abort(K1)

    assert (one.ended, await _resolution(one, "b"), platform.aborted) == ([("b", "aborted")], "aborted", [])


async def test_a_run_another_still_waits_on_goes_on_and_tells_that_one_alone(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await two.park("v", [K2])
    await one.park("b", ["q", "r"], waiter=two.waiter(K1), under=K1)
    await one.index.buffer("b", "b", "q", "yes", waiter=two.waiter(K2, run="run-other"))

    await _abort(K1)
    assert (one.ended, platform.aborted) == ([], [])
    barrier = await one.index.read_barrier("b", "b")
    assert barrier is not None
    assert [waiter.chain_key for waiter in barrier.waiters] == [K2]

    await one.answer("r", "yes")
    assert [key for key, _payload in platform.fired] == [K2]
    assert [key for _end, key in platform.delivered] == [K2]


async def test_a_run_started_at_its_own_door_goes_on_for_that_door(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", ["q"], waiter=two.waiter(K1))

    await _abort(K1)
    assert (two.ended, one.ended, platform.aborted) == ([("a", "aborted")], [], [])

    assert await one.answer("q", "yes") == {"run": "b", "got": {"q": "yes"}}


@pytest.mark.parametrize("asks", [True, False], ids=["asking-beside", "on-calls-alone"])
async def test_each_run_ended_so_leaves_those_it_waited_on_down_to_the_last(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, asks: bool
) -> None:
    await two.park("a", [K1])
    await one.park("b", [K2, *(["r"] if asks else [])], waiter=two.waiter(K1), under=K1)
    await two.park("c", ["q"], waiter=one.waiter(K2), under=K2)

    await _abort(K1)

    assert (sorted(two.ended), one.ended) == ([("a", "aborted"), ("c", "aborted")], [("b", "aborted")])
    assert platform.aborted == [*([("r", "aborted")] if asks else []), ("q", "aborted")]
    assert (platform.fired, platform.delivered) == ([], [])


async def test_the_runs_ended_so_stop_at_the_first_another_still_waits_on(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", [K2], waiter=two.waiter(K1), under=K1)
    await two.park("c", ["q", "p", K3], waiter=one.waiter(K2), under=K2)
    await one.park("d", ["r"], waiter=two.waiter(K3), under=K3)
    await one.park("v", [K4])
    await two.index.buffer("c", "c", "p", "yes", waiter=one.waiter(K4, run="run-other"))

    await _abort(K1)

    assert (two.ended, one.ended, platform.aborted) == ([("a", "aborted")], [("b", "aborted")], [])
    barrier = await two.index.read_barrier("c", "c")
    assert barrier is not None
    assert [waiter.chain_key for waiter in barrier.waiters] == [K4]
    assert await one.index.read_waited_step(K3) == ("d", "d")


@pytest.mark.parametrize("asking", ["", "a", "b", "c", "bc", "abc"])
async def test_runs_that_wait_on_each_other_in_a_circle_are_each_ended_once(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, asking: str
) -> None:
    async def _park(driver: NeutralDriver, step: str, waits_on: str, under: str, by: NeutralDriver) -> None:
        own = [f"q-{step}"] if step in asking else []
        await driver.park(step, [waits_on, *own], waiter=by.waiter(under), under=under)

    await _park(two, "a", K1, K3, two)
    await _park(one, "b", K2, K1, two)
    await _park(two, "c", K3, K2, one)

    await _abort(K1)

    assert (sorted(two.ended), one.ended) == ([("a", "aborted"), ("c", "aborted")], [("b", "aborted")])
    assert (one.asked_to_abort, two.asked_to_abort, platform.aborts_owed) == ([], [], {})
    assert (platform.fired, platform.delivered) == ([], [])


async def test_a_run_whose_end_is_recorded_is_left_as_it_ended(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", ["q"], waiter=two.waiter(K1), under=K1)
    platform.raise_once.add(K1)
    with pytest.raises(ConnectionError):
        await one.answer("q", "yes")
    before = await one.index.read_resolution("b", "b")

    await _abort(K1)

    assert (one.ended, platform.aborted, two.ended) == ([], [], [("a", "aborted")])
    assert await one.index.read_resolution("b", "b") == before


async def test_a_run_driven_as_nobody_is_left_waiting_on_it_is_asked_to_stop_and_ends(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", ["q"], waiter=two.waiter(K1), under=K1)
    async with one.index.claim("b", "b"):
        await _abort(K1)
        assert (one.asked_to_abort, one.ended) == ([("b", "aborted")], [])
        assert two.ended == [("a", "aborted")]

    await platform.redeliver_abort("q")

    assert (one.ended, await _resolution(one, "b"), platform.fired) == ([("b", "aborted")], "aborted", [])


async def test_two_aborts_at_once_that_take_the_last_two_waiters_end_the_run_once(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await two.park("v", [K2])
    await one.park("b", ["q", "r"], waiter=two.waiter(K1), under=K1)
    await one.index.buffer("b", "b", "q", "yes", waiter=two.waiter(K2))

    await asyncio.gather(_abort(K1), _abort(K2))

    assert (one.ended, len(platform.aborted)) == ([("b", "aborted")], 1)
    assert sorted(two.ended) == [("a", "aborted"), ("v", "aborted")]


async def test_a_waiter_written_between_two_aborts_keeps_the_run(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    for step, key in (("a", K1), ("v", K2), ("w", K3)):
        await two.park(step, [key])
    await one.park("b", ["q", "p", "r"], waiter=two.waiter(K1), under=K1)
    await one.index.buffer("b", "b", "q", "yes", waiter=two.waiter(K2))

    await _abort(K1)
    await one.index.buffer("b", "b", "p", "yes", waiter=two.waiter(K3))
    await _abort(K2)

    assert (one.ended, platform.aborted) == ([], [])
    barrier = await one.index.read_barrier("b", "b")
    assert barrier is not None
    assert [waiter.chain_key for waiter in barrier.waiters] == [K3]


async def test_a_waiter_is_taken_off_its_pointer_standing_and_the_write_says_how_many_are_left(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("b", ["q", "r"], waiter=two.waiter(K1), under=K1)
    await one.index.buffer("b", "b", "r", "yes", waiter=two.waiter(K2))

    assert await one.index.remove_waiter("b", "b", K3) == 2
    assert await one.index.remove_waiter("b", "b", K1) == 1
    assert await one.index.remove_waiter("b", "b", K1) == 1
    assert await one.index.read_waited_step(K1) == ("b", "b")
    assert await one.index.read_waited_step(K2) == ("b", "b")
    assert await one.index.remove_waiter("b", "b", K2) == 0
    assert await one.index.remove_waiter("b", "b", K2) == 0
    barrier = await one.index.read_barrier("b", "b")
    assert barrier is not None
    assert barrier.waiters == ()
    assert await one.index.remove_waiter("gone", "gone", K1) is None


async def _waited_by_x_and_v(one: NeutralDriver, two: NeutralDriver, v_members: list[str]) -> None:
    """B, a call, parks on two questions; X waits for it, and V, which answers one of them, waits for it too."""
    await two.park("x", [K1])
    await two.park("v", v_members)
    await one.park("b", ["q", "r"], waiter=two.waiter(K1, run="run-x"), under=K1)
    await one.index.buffer("b", "b", "q", "yes", waiter=two.waiter(K2, run="run-v"))


async def _waiters(driver: NeutralDriver, step: str) -> list[str]:
    barrier = await driver.index.read_barrier(step, step)
    assert barrier is not None
    return [waiter.chain_key for waiter in barrier.waiters]


@pytest.mark.parametrize("death", ["its run's kill", "a give-up"])
async def test_a_waiter_that_died_another_way_leaves_the_list_and_the_abort_of_the_last_live_one_ends_the_run(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, death: str
) -> None:
    if death == "a give-up":
        await _waited_by_x_and_v(one, two, [K2, "vq"])
        await give_up("vq", _failure())
    else:
        await _waited_by_x_and_v(one, two, [K2])
        await kill(K2, "taken down", continuation_tool=None, run_delivery_id="run-v")
    assert (await _waiters(one, "b"), one.ended) == ([K1], [])

    await _abort(K1)

    assert (one.ended, platform.aborted) == ([("b", "aborted")], [("r", "aborted")])


@pytest.mark.parametrize("death", ["its run's kill", "a give-up"])
async def test_a_run_whose_waiters_all_died_another_way_ends_at_the_last_ones_death(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, death: str
) -> None:
    await two.park("v", [K2, "vq"])
    await one.park("b", ["q"], waiter=two.waiter(K2, run="run-v"), under=K2)

    if death == "a give-up":
        await give_up("vq", _failure())
    else:
        await kill(K2, "taken down", continuation_tool=None, run_delivery_id="run-v")

    reason = "gone" if death == "a give-up" else "taken down"
    assert (one.ended, platform.aborted) == ([("b", reason)], [("q", reason)])
    assert await _resolution(one, "b") == "aborted"


__all__ = ["one", "platform", "two"]
