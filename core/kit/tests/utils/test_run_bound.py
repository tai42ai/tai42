"""The run's bound: set only inside ``bounded_run()``, cutting the run ahead of its end, settling what it owes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

import pytest

from tai42_kit.time_testing import park_until, poll_until, wait_reached
from tai42_kit.utils.run_bound import RunBound, bounded_run, hold_cut, run_bound


def test_a_run_is_unbounded_outside_the_scope() -> None:
    assert run_bound() is None


async def test_the_scope_sets_the_run_s_bound_and_resets_it() -> None:
    async with bounded_run(30) as bound:
        assert run_bound() is bound
    assert run_bound() is None


async def test_the_bound_ends_its_seconds_after_the_run_started() -> None:
    before = time.monotonic()
    async with bounded_run(30) as bound:
        after = time.monotonic()
        assert before + 30 <= bound.ends_at <= after + 30
        assert 29 < bound.seconds_left() <= 30


def test_the_seconds_left_of_a_bound_that_passed_are_zero() -> None:
    assert RunBound(-5).seconds_left() == 0.0


@pytest.mark.parametrize("seconds", [30, 60])
async def test_a_scope_inside_a_bounded_run_that_would_not_end_sooner_yields_the_run_s_bound(seconds: float) -> None:
    async with bounded_run(30) as outer:
        async with bounded_run(seconds) as inner:
            assert inner is outer
            assert run_bound() is outer
        assert run_bound() is outer
    assert run_bound() is None


async def test_a_scope_inside_a_bounded_run_that_ends_sooner_has_its_own_tighter_bound() -> None:
    async with bounded_run(30) as outer:
        async with bounded_run(5) as inner:
            assert run_bound() is inner
            assert inner.ends_at < outer.ends_at
        assert run_bound() is outer
    assert run_bound() is None


async def test_the_cut_of_a_tighter_inner_scope_leaves_the_run_around_it_uncut() -> None:
    inner: list[RunBound] = []

    async def tighter_run() -> None:
        async with bounded_run(0.05) as bound:
            inner.append(bound)
            await _sleep_past_every_clock()

    async with bounded_run(30) as outer:
        with pytest.raises(TimeoutError):
            await tighter_run()
        assert inner[0].timed_out() is True
        assert outer.timed_out() is False
        assert outer.seconds_left() > 1


async def test_the_bound_is_reset_when_the_run_raises() -> None:
    with pytest.raises(RuntimeError):
        async with bounded_run(30):
            raise RuntimeError("boom")
    assert run_bound() is None


async def test_the_owed_work_runs_in_order_at_the_exit_after_the_body_returned() -> None:
    events: list[str] = []

    def owe(name: str) -> None:
        async def work() -> None:
            events.append(f"{name}, bound set: {run_bound() is not None}")

        bound = run_bound()
        assert bound is not None
        bound.once_ended(work)

    async with bounded_run(30):
        owe("first")
        owe("second")
        events.append("body returned")

    assert events == ["body returned", "first, bound set: True", "second, bound set: True"]
    assert run_bound() is None


@pytest.mark.parametrize("raised", [RuntimeError("boom"), asyncio.CancelledError()], ids=["error", "cancelled"])
async def test_the_owed_work_runs_at_the_exit_when_the_body_raised(raised: BaseException) -> None:
    events: list[str] = []

    async def work() -> None:
        events.append("owed work")

    async def run() -> None:
        async with bounded_run(30) as bound:
            bound.once_ended(work)
            raise raised

    with pytest.raises(type(raised)):
        await run()

    assert events == ["owed work"]
    assert run_bound() is None


async def test_owed_work_owed_inside_an_inner_scope_runs_at_the_run_s_exit() -> None:
    events: list[str] = []

    async def work() -> None:
        events.append("owed work")

    async with bounded_run(30):
        async with bounded_run(5) as inner:
            inner.once_ended(work)
        assert events == []
    assert events == ["owed work"]


async def test_a_raise_from_owed_work_propagates_with_the_run_s_error_as_its_context() -> None:
    run_error = RuntimeError("the run failed")
    owed_error = ValueError("the owed work failed")
    after: list[str] = []

    async def failing() -> None:
        raise owed_error

    async def later() -> None:
        after.append("later work")

    async def run() -> None:
        async with bounded_run(30) as bound:
            bound.once_ended(failing)
            bound.once_ended(later)
            raise run_error

    with pytest.raises(ValueError, match="the owed work failed") as raised:
        await run()

    assert raised.value is owed_error
    assert raised.value.__context__ is run_error
    # The work owed after the one that raised still ran.
    assert after == ["later work"]
    assert run_bound() is None


async def test_several_raises_from_owed_work_propagate_together() -> None:
    async def failing() -> None:
        raise ValueError("owed work failed")

    async def run() -> None:
        async with bounded_run(30) as bound:
            bound.once_ended(failing)
            bound.once_ended(failing)

    with pytest.raises(ExceptionGroup) as raised:
        await run()

    assert [type(error) for error in raised.value.exceptions] == [ValueError, ValueError]


async def test_work_owed_to_a_bound_that_settled_raises() -> None:
    # A task created inside the run copies its bound and may outlive the run's exit: work it owes
    # then would never run, so owing it raises.
    async def owed() -> None:
        return None

    async with bounded_run(60) as bound:
        pass

    with pytest.raises(RuntimeError, match="the bounded run has already settled the work it owed at its exit"):
        bound.once_ended(owed)


async def test_work_owed_while_the_bound_settles_raises_from_the_settle() -> None:
    ran: list[str] = []

    async def late() -> None:
        ran.append("late")

    async def owing_more() -> None:
        current = run_bound()
        assert current is not None
        current.once_ended(late)

    async def run() -> None:
        async with bounded_run(60) as bound:
            bound.once_ended(owing_more)

    with pytest.raises(RuntimeError, match="already settled"):
        await run()

    assert ran == []


class _OwnError(Exception):
    """A run's own failure."""


async def _sleep_past_every_clock() -> None:
    await asyncio.sleep(30)


@pytest.mark.parametrize(("seconds", "handling"), [(0.01, 0.005), (4, 2.0), (6, 3.0), (10, 3.0), (300, 3.0)])
def test_the_handling_window_is_three_seconds_or_half_of_a_shorter_bound(seconds: float, handling: float) -> None:
    bound = RunBound(seconds)

    assert bound.seconds == seconds
    assert bound.handling_seconds == handling
    assert bound.cuts_at == pytest.approx(bound.ends_at - handling)
    assert bound.timed_out() is False


async def test_a_run_past_its_cut_is_cancelled_there_and_reads_that_its_time_is_spent() -> None:
    seen: list[bool] = []
    started = time.monotonic()

    async def run() -> None:
        async with bounded_run(0.4) as bound:
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                seen.append(bound.timed_out())
                raise

    with pytest.raises(TimeoutError):
        await run()

    assert seen == [True]
    assert time.monotonic() - started >= 0.2


async def test_a_run_that_handles_its_cut_leaves_with_its_own_error() -> None:
    async def run() -> None:
        async with bounded_run(0.4):
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                raise _OwnError("handled") from None

    with pytest.raises(_OwnError, match="handled"):
        await run()


async def test_a_run_that_handles_its_cut_leaves_with_its_own_value() -> None:
    async def run() -> str:
        async with bounded_run(0.4):
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                await asyncio.sleep(0)
            return "answered"

    assert await run() == "answered"


async def test_handling_that_overruns_the_window_is_cancelled_at_the_bound() -> None:
    cancels: list[str] = []
    started = time.monotonic()

    async def run() -> None:
        async with bounded_run(0.4):
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                cancels.append("cut")
                try:
                    await _sleep_past_every_clock()
                except asyncio.CancelledError:
                    cancels.append("end")
                    raise

    with pytest.raises(TimeoutError):
        await run()

    assert cancels == ["cut", "end"]
    assert time.monotonic() - started >= 0.4


async def test_a_cancel_from_outside_is_not_the_bound_s_cut() -> None:
    bounds: list[RunBound] = []
    running = asyncio.Event()

    async def run() -> None:
        async with bounded_run(30) as bound:
            bounds.append(bound)
            running.set()
            await _sleep_past_every_clock()

    task = asyncio.create_task(run())
    await wait_reached(running, "the run")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert bounds[0].timed_out() is False


async def test_a_run_s_own_timeout_error_before_the_cut_is_not_the_bound_s_cut() -> None:
    own = TimeoutError("the run's own")
    bounds: list[RunBound] = []

    async def raising_run() -> None:
        async with bounded_run(30) as bound:
            bounds.append(bound)
            raise own

    with pytest.raises(TimeoutError) as raised:
        await raising_run()

    assert raised.value is own
    assert bounds[0].timed_out() is False


async def test_the_cut_of_a_bounded_run_reaches_a_scope_inside_it() -> None:
    seen: list[bool] = []

    async def run() -> None:
        async with bounded_run(0.1), bounded_run(30) as inner:
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                seen.append(inner.timed_out())
                raise

    with pytest.raises(TimeoutError):
        await run()

    assert seen == [True]


async def test_the_owed_work_settles_after_a_cut_outside_both_clocks() -> None:
    events: list[str] = []

    async def work() -> None:
        # Past the end of the bound: no clock of the run cuts what it owes.
        await asyncio.sleep(0.3)
        events.append("owed work")

    async def run() -> None:
        async with bounded_run(0.2) as bound:
            bound.once_ended(work)
            await _sleep_past_every_clock()

    with pytest.raises(TimeoutError):
        await run()

    assert events == ["owed work"]


async def test_the_seconds_left_after_the_cut_are_the_handling_window() -> None:
    left: list[float] = []

    async def run() -> None:
        async with bounded_run(1) as bound:
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                left.append(bound.seconds_left())
                raise

    with pytest.raises(TimeoutError):
        await run()

    assert 0 < left[0] <= 0.5


async def _re_raise_the_cut() -> None:
    raise asyncio.CancelledError


async def _fail_on_the_cut() -> None:
    raise _OwnError


async def _outlast_the_window() -> None:
    await _sleep_past_every_clock()


async def _own_timeout_on_the_cut() -> None:
    raise TimeoutError("the handling's own")


@pytest.mark.parametrize(
    ("handling", "error", "said"),
    [
        (_fail_on_the_cut, _OwnError, "handled: the run ended with its own result"),
        (_own_timeout_on_the_cut, TimeoutError, "handled: the run ended with its own result"),
        (_re_raise_the_cut, TimeoutError, "unhandled: ended at the cut"),
        (_outlast_the_window, TimeoutError, "ended: its handling overran the 0.1s window"),
    ],
    ids=["handled", "handled-with-a-timeout-error", "unhandled", "overrun"],
)
async def test_a_cut_run_is_one_warning_that_says_how_it_ended(
    caplog: pytest.LogCaptureFixture,
    handling: Callable[[], Awaitable[None]],
    error: type[Exception],
    said: str,
) -> None:
    async def run() -> None:
        async with bounded_run(0.2):
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                await handling()

    with caplog.at_level(logging.WARNING, logger="tai42_kit.utils.run_bound"), pytest.raises(error):
        await run()

    assert [record.getMessage() for record in caplog.records] == [f"run cut at its 0.2s bound ({said})"]


async def test_a_cut_run_cancelled_from_outside_while_it_handles_the_cut_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    handling = asyncio.Event()

    async def run() -> None:
        async with bounded_run(2):
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                handling.set()
                await _sleep_past_every_clock()

    with caplog.at_level(logging.WARNING, logger="tai42_kit.utils.run_bound"):
        task = asyncio.create_task(run())
        await wait_reached(handling, "the cut's handling")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert [record.getMessage() for record in caplog.records] == [
        "run cut at its 2s bound (cancelled while handling the cut)"
    ]


async def test_a_run_that_ends_in_time_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="tai42_kit.utils.run_bound"):
        async with bounded_run(30):
            pass
    assert caplog.records == []


async def test_a_failure_being_handled_is_not_cut_and_has_until_the_bound_ends() -> None:
    async def run() -> None:
        async with bounded_run(0.6) as bound:
            with hold_cut():
                await asyncio.sleep(0.4)
                assert bound.timed_out() is False
            raise _OwnError("handled")

    with pytest.raises(_OwnError, match="handled"):
        await run()


async def test_a_run_that_goes_on_after_handling_a_failure_past_the_cut_is_cut_half_way_to_the_end() -> None:
    seen: list[str] = []

    async def run() -> None:
        async with bounded_run(1.0) as bound:
            with hold_cut():
                await asyncio.sleep(0.6)
                seen.append("handled")
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                assert 0.1 < bound.seconds_left() <= 0.2
                seen.append(f"cut {bound.timed_out()}")
                raise

    with pytest.raises(TimeoutError):
        await run()
    assert seen == ["handled", "cut True"]


async def test_a_run_leaving_with_a_failure_it_handled_past_the_cut_keeps_that_failure() -> None:
    recorded: list[str] = []

    async def run() -> None:
        async with bounded_run(1.0):
            try:
                with hold_cut():
                    await asyncio.sleep(0.6)
                    raise _OwnError("handled")
            finally:
                await asyncio.sleep(0.02)
                recorded.append("recorded")

    with pytest.raises(_OwnError, match="handled"):
        await run()
    assert recorded == ["recorded"]


async def test_a_failure_handled_before_the_cut_leaves_the_cut_where_it_was() -> None:
    async def run() -> None:
        async with bounded_run(0.6) as bound:
            with hold_cut(), hold_cut():
                pass
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                assert 0.2 < bound.seconds_left() <= 0.3
                raise

    with pytest.raises(TimeoutError):
        await run()


async def test_a_failure_still_being_handled_at_the_end_of_the_bound_is_ended_there(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bounds: list[RunBound] = []

    async def run() -> None:
        async with bounded_run(0.3) as bound:
            bounds.append(bound)
            with hold_cut():
                await _sleep_past_every_clock()

    with caplog.at_level(logging.WARNING, logger="tai42_kit.utils.run_bound"), pytest.raises(TimeoutError):
        await run()
    assert bounds[0].timed_out() is True
    assert [record.getMessage() for record in caplog.records] == [
        "run cut at its 0.3s bound (ended: its handling overran the 0.15s window)"
    ]


async def test_handling_a_failure_in_a_tighter_scope_holds_the_cut_of_the_run_around_it() -> None:
    async def run() -> None:
        async with bounded_run(1.0), bounded_run(0.9):
            with hold_cut():
                await asyncio.sleep(0.7)
            raise _OwnError("handled")

    with pytest.raises(_OwnError, match="handled"):
        await run()


async def test_handling_a_failure_outside_a_bounded_run_changes_nothing() -> None:
    with hold_cut():
        assert run_bound() is None


async def test_the_cut_is_held_until_the_last_of_several_holders_lets_go() -> None:
    finished: list[float] = []

    async def hold(seconds: float) -> None:
        with hold_cut():
            await asyncio.sleep(seconds)
            finished.append(seconds)

    async def run() -> None:
        async with bounded_run(0.8):
            await asyncio.gather(hold(0.1), hold(0.6), _sleep_past_every_clock())

    with pytest.raises(TimeoutError):
        await run()
    assert finished == [0.1, 0.6]


async def test_a_task_that_outlived_its_run_holds_nothing() -> None:
    ended = asyncio.Event()

    async def outlive() -> bool:
        await park_until(ended)
        with hold_cut():
            return True

    async with bounded_run(30):
        task = asyncio.create_task(outlive())
    ended.set()
    assert await task is True


async def test_a_run_that_handles_its_cut_may_hold_it() -> None:
    async def run() -> None:
        async with bounded_run(0.2):
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                with hold_cut():
                    await asyncio.sleep(0)
                raise _OwnError("handled") from None

    with pytest.raises(_OwnError, match="handled"):
        await run()


async def _seen_at_the_cancel(seconds: float, *, cancel_after: float | None = None) -> list[bool]:
    """``[timed_out, cancelled_elsewhere]`` as a nested task's failure path reads them at its cancel."""
    seen: list[bool] = []

    async def work(bound: RunBound) -> None:
        try:
            await _sleep_past_every_clock()
        except asyncio.CancelledError:
            seen.extend([bound.timed_out(), bound.cancelled_elsewhere()])
            raise

    async def run() -> None:
        async with bounded_run(seconds) as bound:
            await asyncio.create_task(work(bound))

    task = asyncio.create_task(run())
    if cancel_after is not None:
        await asyncio.sleep(cancel_after)
        task.cancel()
    with pytest.raises((TimeoutError, asyncio.CancelledError)):
        await task
    return seen


async def test_a_cut_alone_is_no_cancel_from_elsewhere() -> None:
    assert await _seen_at_the_cancel(0.4) == [True, False]


async def test_a_cancel_from_elsewhere_is_told_from_the_cut() -> None:
    assert await _seen_at_the_cancel(30, cancel_after=0.05) == [False, True]


async def test_a_cut_that_lands_while_a_cancel_from_elsewhere_unwinds_does_not_hide_it() -> None:
    async def run() -> None:
        async with bounded_run(0.6) as bound:
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                with contextlib.suppress(asyncio.CancelledError):
                    await _sleep_past_every_clock()
                assert (bound.timed_out(), bound.cancelled_elsewhere()) == (True, True)
                raise

    task = asyncio.create_task(run())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_cancel_from_before_the_run_is_not_one_of_the_run() -> None:
    async def run() -> bool:
        with contextlib.suppress(asyncio.CancelledError):
            await _sleep_past_every_clock()
        async with bounded_run(30) as bound:
            return bound.cancelled_elsewhere()

    task = asyncio.create_task(run())
    await asyncio.sleep(0)
    task.cancel()
    assert await task is False


async def test_the_cut_of_the_run_around_a_tighter_scope_is_no_cancel_from_elsewhere() -> None:
    async with bounded_run(0.6) as outer, bounded_run(0.4) as inner:
        with contextlib.suppress(asyncio.CancelledError):
            await _sleep_past_every_clock()
        with contextlib.suppress(asyncio.CancelledError):
            await poll_until(outer.timed_out)
        assert (inner.timed_out(), outer.timed_out()) == (True, True)
        assert inner.cancelled_elsewhere() is False


@pytest.mark.parametrize("held_for", [0.6, 0.65])
async def test_a_tighter_scope_s_held_cut_never_lands_after_the_cut_of_the_run_around_it(held_for: float) -> None:
    seen: list[bool] = []

    async def run() -> None:
        async with bounded_run(1.4), bounded_run(1.0) as inner:
            with hold_cut():
                await asyncio.sleep(held_for)
            try:
                await _sleep_past_every_clock()
            except asyncio.CancelledError:
                seen.extend([inner.timed_out(), inner.cancelled_elsewhere()])
                raise

    with pytest.raises(TimeoutError):
        await run()
    assert seen == [True, False]
