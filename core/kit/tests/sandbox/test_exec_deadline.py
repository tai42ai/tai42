"""An exec's deadline, and the bounded read of its output."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.sandbox import SandboxExecTimeoutError

from tai42_kit.sandbox.exec_deadline import (
    DeadlineStop,
    DeadlineVerdict,
    ExecDeadline,
    receive_within,
    starting_within,
    timing_out_as,
)
from tai42_kit.time_testing import in_virtual_time


@pytest.mark.parametrize("remaining", [0.0, -1.0])
async def test_a_passed_bound_still_returns_an_item_already_held(remaining: float) -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    queue.put_nowait("held")
    assert await receive_within(queue.get, remaining, ()) == (True, "held")
    assert queue.empty()


@in_virtual_time
async def test_a_passed_bound_with_nothing_held_returns_at_once_and_takes_nothing() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await receive_within(queue.get, 0.0, ()) == (False, None)
    assert loop.time() - started == 0
    # The cancelled receive took nothing: an item queued after it is still there.
    queue.put_nowait("later")
    assert queue.get_nowait() == "later"


async def test_a_bound_that_passes_with_nothing_received_returns_nothing() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    assert await receive_within(queue.get, 0.02, ()) == (False, None)


@in_virtual_time
async def test_a_wake_ends_the_wait_before_the_bound() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    wake = asyncio.Event()
    asyncio.get_running_loop().call_later(0.02, wake.set)
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await receive_within(queue.get, 10.0, (wake,)) == (False, None)
    assert loop.time() - started == pytest.approx(0.02)


async def test_a_wake_already_set_is_not_waited_on() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    wake = asyncio.Event()
    wake.set()
    asyncio.get_running_loop().call_later(0.02, queue.put_nowait, "item")
    assert await receive_within(queue.get, 10.0, (wake,)) == (True, "item")


async def test_with_no_bound_the_wait_ends_with_the_item() -> None:
    assert await receive_within(lambda: asyncio.sleep(0.01, "late"), None, ()) == (True, "late")


async def test_the_stop_of_an_exec_with_no_deadline_is_never_armed_nor_due() -> None:
    async def stop() -> DeadlineVerdict:
        raise AssertionError("the exec has no deadline to be stopped at")

    unbounded = DeadlineStop(None, stop)
    unbounded.disarm()
    assert (unbounded.armed, unbounded.due(), unbounded.left(), unbounded.task) == (False, None, None, None)


@in_virtual_time
async def test_a_start_unanswered_at_the_deadline_is_the_exec_s_timeout() -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(SandboxExecTimeoutError) as raised:
        async with starting_within(ExecDeadline.from_now(5)):
            await asyncio.Event().wait()
    timeout = raised.value
    assert (timeout.timeout_seconds, timeout.stdout_len, timeout.stderr_len) == (5, 0, 0)
    assert loop.time() - started == pytest.approx(5)


@pytest.mark.parametrize("timeout_seconds", [5, None])
async def test_a_timeout_of_the_start_s_own_is_raised_as_it_came(timeout_seconds: float | None) -> None:
    own = TimeoutError("the connect timed out")
    deadline = None if timeout_seconds is None else ExecDeadline.from_now(timeout_seconds)
    with pytest.raises(TimeoutError) as raised:
        async with starting_within(deadline):
            raise own
    assert raised.value is own


async def test_a_start_with_no_deadline_is_waited_for() -> None:
    async with starting_within(None):
        assert await asyncio.sleep(0.01, "started") == "started"


def test_a_timeout_of_what_was_left_is_raised_as_one_of_the_whole_time() -> None:
    cause = OSError("the count failed")
    passed = SandboxExecTimeoutError(timeout_seconds=1.5, stdout_len=3, stderr_len=4)
    passed.add_note("a note")
    with pytest.raises(SandboxExecTimeoutError) as raised, timing_out_as(5):
        raise passed from cause
    timeout = raised.value
    assert (timeout.timeout_seconds, timeout.stdout_len, timeout.stderr_len) == (5, 3, 4)
    assert (timeout.__notes__, timeout.__cause__) == (["a note"], cause)
