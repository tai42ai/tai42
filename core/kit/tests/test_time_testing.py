"""The time helpers for tests: a wait polls to one bound, a stand-in parks by name, and the virtual clock jumps to its
timers."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from tai42_kit import time_testing
from tai42_kit.time_testing import (
    VirtualClockEventLoop,
    condition_holds_within_bound,
    condition_holds_within_bound_blocking,
    in_virtual_time,
    park_until,
    park_until_blocking,
    park_until_first_done,
    poll_until,
    poll_until_blocking,
    run_on_virtual_clock,
    wait_reached,
)


async def test_a_condition_that_holds_is_answered_true_and_an_awaitable_answer_is_awaited() -> None:
    asks: list[int] = []

    async def holds_on_the_third_ask() -> bool:
        asks.append(1)
        return len(asks) == 3

    assert await condition_holds_within_bound(holds_on_the_third_ask) is True
    assert len(asks) == 3


async def test_a_condition_that_never_holds_is_answered_false_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    assert await condition_holds_within_bound(lambda: False) is False


def test_a_condition_that_holds_is_answered_true_off_the_loop() -> None:
    asks: list[int] = []

    def holds_on_the_third_ask() -> bool:
        asks.append(1)
        return len(asks) == 3

    assert condition_holds_within_bound_blocking(holds_on_the_third_ask) is True
    assert len(asks) == 3


def test_a_condition_that_never_holds_is_answered_false_at_the_bound_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    assert condition_holds_within_bound_blocking(lambda: False) is False


async def test_poll_until_returns_once_the_predicate_holds() -> None:
    flag = asyncio.Event()
    asyncio.get_running_loop().call_soon(flag.set)
    await poll_until(flag.is_set)


async def test_poll_until_raises_when_the_bound_passes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    with pytest.raises(AssertionError, match=r"^condition not met within 0\.05s$"):
        await poll_until(lambda: False)


async def test_wait_reached_returns_once_the_event_is_set() -> None:
    reached = asyncio.Event()
    asyncio.get_running_loop().call_soon(reached.set)
    await wait_reached(reached, "the stand-in's park")


async def test_wait_reached_raises_naming_what_was_never_reached_when_the_bound_passes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    with pytest.raises(AssertionError, match=r"^the stand-in's park was never reached within 0\.05s$"):
        await wait_reached(asyncio.Event(), "the stand-in's park")


def test_poll_until_blocking_returns_once_another_thread_makes_the_predicate_hold() -> None:
    flag = threading.Event()
    setter = threading.Thread(target=flag.set)
    setter.start()
    poll_until_blocking(flag.is_set)
    poll_until_blocking(lambda: not setter.is_alive())


async def test_park_until_returns_once_released() -> None:
    released = asyncio.Event()
    parked = asyncio.ensure_future(park_until(released))
    await asyncio.sleep(0)
    assert not parked.done()
    released.set()
    await asyncio.wait_for(parked, time_testing.WAIT_TIMEOUT_S)


async def test_park_until_first_done_returns_the_task_that_ended_first_and_leaves_the_other_pending() -> None:
    released = asyncio.Event()
    ends = asyncio.ensure_future(asyncio.sleep(0))
    parked = asyncio.ensure_future(park_until(released))
    done = await asyncio.wait_for(park_until_first_done({ends, parked}), time_testing.WAIT_TIMEOUT_S)
    assert done == {ends}
    assert not parked.done()
    released.set()
    await asyncio.wait_for(parked, time_testing.WAIT_TIMEOUT_S)


def test_park_until_blocking_returns_once_another_thread_releases_it() -> None:
    released = threading.Event()
    threading.Timer(0.01, released.set).start()
    park_until_blocking(released)
    assert released.is_set()


def test_poll_until_blocking_raises_when_the_bound_passes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    with pytest.raises(AssertionError, match=r"^condition not met within 0\.05s$"):
        poll_until_blocking(lambda: False)


def test_the_virtual_clock_jumps_to_each_timer_and_takes_no_host_time() -> None:
    seen: list[float] = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        assert isinstance(loop, VirtualClockEventLoop)
        seen.append(loop.time())
        # An hour lived on the host would run past the suite's per-test timeout.
        await asyncio.sleep(3600)
        seen.append(loop.time())
        await asyncio.sleep(0.25)
        seen.append(loop.time())

    run_on_virtual_clock(scenario)

    assert seen == [0.0, 3600.0, 3600.25]


def test_the_virtual_clock_serves_ready_work_before_it_jumps() -> None:
    order: list[str] = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        loop.call_later(1, order.append, "timer")
        loop.call_soon(order.append, "ready")
        await asyncio.sleep(2)

    run_on_virtual_clock(scenario)

    assert order == ["ready", "timer"]


def test_a_scenario_that_ran_work_on_the_default_executor_closes_with_its_threads_joined() -> None:
    ran_on: list[threading.Thread] = []

    async def scenario() -> None:
        await asyncio.to_thread(lambda: ran_on.append(threading.current_thread()))

    run_on_virtual_clock(scenario)

    assert [thread.is_alive() for thread in ran_on] == [False]


def test_in_virtual_time_puts_the_time_module_s_clocks_on_the_loop_and_restores_them() -> None:
    host_time, host_monotonic = time.time, time.monotonic
    seen: dict[str, float] = {}

    @in_virtual_time
    async def scenario(offset: float) -> None:
        before = time.time()
        await asyncio.sleep(offset)
        seen["wall"] = time.time() - before
        seen["monotonic"] = time.monotonic()
        seen["loop"] = asyncio.get_running_loop().time()

    scenario(12.5)

    assert seen == {"wall": 12.5, "monotonic": 12.5, "loop": 12.5}
    assert (time.time, time.monotonic) == (host_time, host_monotonic)
