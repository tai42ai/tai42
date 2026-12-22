"""Cleanup work runs to its end through every cancellation of the caller, within its deadline, then the cancel."""

from __future__ import annotations

import asyncio

import anyio
import pytest

from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, park_until, wait_reached
from tai42_kit.utils.uncancellable_wait import (
    finish_after_failure,
    finish_through_cancellation,
    wait_through_cancellation,
)


class _Work:
    """Work that takes several wake-ups to finish, as a cleanup's API round trips do."""

    def __init__(self, steps: int) -> None:
        self.steps = steps
        self.done_steps = 0
        self.started = asyncio.Event()

    async def run(self) -> str:
        self.started.set()
        for _ in range(self.steps):
            await asyncio.sleep(0)
            self.done_steps += 1
        return "finished"


async def test_a_wait_no_cancellation_reaches_returns_none_once_the_work_ended() -> None:
    work = _Work(steps=3)
    task = asyncio.ensure_future(work.run())

    assert await wait_through_cancellation(task) is None
    assert task.result() == "finished"


async def test_a_wait_does_not_raise_the_work_s_own_error() -> None:
    async def _fails() -> None:
        raise RuntimeError("delete failed")

    task = asyncio.ensure_future(_fails())

    assert await wait_through_cancellation(task) is None
    assert isinstance(task.exception(), RuntimeError)


async def test_a_wait_an_anyio_scope_cancels_runs_the_work_to_its_end_and_returns_the_cancellation() -> None:
    work = _Work(steps=5)
    task = asyncio.ensure_future(work.run())
    outcome: list[asyncio.CancelledError | None] = []

    with anyio.CancelScope() as scope:
        scope.cancel()
        cancelled = await wait_through_cancellation(task)
        outcome.append(cancelled)
        if cancelled is not None:
            # The caller re-raises the cancellation once it read the work's outcome.
            raise cancelled

    assert scope.cancelled_caught
    [cancelled] = outcome
    assert isinstance(cancelled, asyncio.CancelledError)
    assert task.result() == "finished"
    assert work.done_steps == 5


async def test_a_wait_a_plain_cancel_reaches_again_and_again_still_runs_the_work_to_its_end() -> None:
    release = asyncio.Event()

    async def _held() -> str:
        await park_until(release)
        return "finished"

    task = asyncio.ensure_future(_held())
    waiter = asyncio.ensure_future(wait_through_cancellation(task))
    await asyncio.sleep(0)
    for _ in range(3):
        waiter.cancel()
        await asyncio.sleep(0)
        assert not waiter.done()
    release.set()

    cancelled = await waiter
    assert isinstance(cancelled, asyncio.CancelledError)
    assert task.result() == "finished"


async def test_a_wait_never_cancels_the_work_it_waits_on() -> None:
    work = _Work(steps=2)
    task = asyncio.ensure_future(work.run())
    waiter = asyncio.ensure_future(wait_through_cancellation(task))
    await wait_reached(work.started, "the work's start")
    waiter.cancel()

    await waiter
    assert not task.cancelled()
    assert task.result() == "finished"


@in_virtual_time
async def test_a_bounded_wait_cancels_the_task_at_its_deadline_and_awaits_its_end() -> None:
    dying: list[str] = []

    async def _slow_to_die() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)
            dying.append("ended")
            raise

    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(_slow_to_die())
    started = loop.time()

    assert await wait_through_cancellation(task, until=started + 0.05) is None
    assert task.cancelled()
    assert dying == ["ended"]
    # The deadline, then the task's own end.
    assert loop.time() - started == pytest.approx(0.05 + 0.02)


async def test_a_bounded_wait_cancelled_returns_the_first_cancellation_once_the_deadline_cut_the_task() -> None:
    task = asyncio.ensure_future(asyncio.Event().wait())
    loop = asyncio.get_running_loop()
    waiter = asyncio.ensure_future(wait_through_cancellation(task, until=loop.time() + 0.05))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.sleep(0.01)
    waiter.cancel()

    cancelled = await waiter
    assert isinstance(cancelled, asyncio.CancelledError)
    assert task.cancelled()


@in_virtual_time
async def test_a_wait_whose_task_ends_before_its_deadline_leaves_the_task_as_it_ended() -> None:
    work = _Work(steps=2)
    task = asyncio.ensure_future(work.run())
    loop = asyncio.get_running_loop()

    assert await wait_through_cancellation(task, until=loop.time() + 0.05) is None
    await asyncio.sleep(0.1)
    assert task.result() == "finished"


async def _fails_after(work: _Work) -> None:
    await work.run()
    raise RuntimeError("delete failed")


async def test_a_finish_after_a_cancellation_runs_the_work_through_further_cancels_then_raises_the_first() -> None:
    work = _Work(steps=5)
    landed = asyncio.CancelledError("the first")

    async def _after() -> None:
        await finish_after_failure(_fails_after(work), landed, timeout_seconds=5, what="the end")

    finishing = asyncio.ensure_future(_after())
    await wait_reached(work.started, "the work's start")
    finishing.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await finishing
    assert raised.value is landed
    assert work.done_steps == 5
    assert raised.value.__notes__ == ["the end failed: RuntimeError('delete failed')"]


@in_virtual_time
async def test_a_finish_whose_work_outlives_its_bound_cuts_it_and_notes_the_cut() -> None:
    failed = RuntimeError("the create failed")
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(RuntimeError) as raised:
        await asyncio.wait_for(
            finish_after_failure(asyncio.Event().wait(), failed, timeout_seconds=0.1, what="the end"), WAIT_TIMEOUT_S
        )
    assert raised.value is failed
    assert raised.value.__notes__ == ["the end was cut at 0.1 s"]
    assert loop.time() - started == pytest.approx(0.1)


async def test_a_finish_after_an_error_raises_a_cancellation_met_during_the_work_with_the_error_noted() -> None:
    release = asyncio.Event()
    failed = RuntimeError("the create failed")

    async def _held() -> None:
        await park_until(release)

    finishing = asyncio.ensure_future(finish_after_failure(_held(), failed, timeout_seconds=5, what="the end"))
    await asyncio.sleep(0)
    finishing.cancel()
    await asyncio.sleep(0.01)
    assert not finishing.done()
    release.set()

    with pytest.raises(asyncio.CancelledError) as raised:
        await finishing
    assert raised.value.__notes__ == ["the end follows a failure: RuntimeError('the create failed')"]


async def test_a_finish_after_an_error_whose_work_ends_raises_that_error() -> None:
    work = _Work(steps=2)
    failed = RuntimeError("the create failed")

    with pytest.raises(RuntimeError) as raised:
        await finish_after_failure(work.run(), failed, timeout_seconds=5, what="the end")
    assert raised.value is failed
    assert work.done_steps == 2
    assert getattr(raised.value, "__notes__", []) == []


async def test_a_finish_with_no_cancellation_returns_the_work_s_result_or_raises_its_error() -> None:
    assert await finish_through_cancellation(_Work(steps=3).run(), what="the close") == "finished"
    with pytest.raises(RuntimeError, match=r"^delete failed$"):
        await finish_through_cancellation(_fails_after(_Work(steps=1)), what="the close")


async def test_a_finish_cancelled_twice_runs_the_work_to_its_end_then_raises_the_cancel_its_failure_noted() -> None:
    work = _Work(steps=5)
    finishing = asyncio.ensure_future(finish_through_cancellation(_fails_after(work), what="the close"))
    await asyncio.sleep(0)
    finishing.cancel()
    await asyncio.sleep(0)
    finishing.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await finishing
    assert work.done_steps == 5
    assert raised.value.__notes__ == ["the close failed: RuntimeError('delete failed')"]
