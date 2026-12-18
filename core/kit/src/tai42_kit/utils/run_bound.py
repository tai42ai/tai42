"""The bound of a bounded run: where it is cut for time, the latest it ends, and the work it owes at its exit.

A dispatched backend job runs under its job budget, which no backend can lengthen once the
job runs, and a live caller's turn runs under the turn budget (``TAI_TURN_TIMEOUT_SECONDS``)
once that budget is armed. :func:`bounded_run` is the one place that cuts such a run for time.
It cuts the run :attr:`RunBound.handling_seconds` ahead of the bound's end: the run is
cancelled, reads from :meth:`RunBound.timed_out` that its time is spent (any other cancellation
leaves that ``False``), and has that window to handle its own failure — record it, tell whoever
it tells — and to end with its own error or value. A run still going at the end of the bound is
cancelled again there, so its caller is answered by then. A run already handling a failure
when the cut is due holds it off with :func:`hold_cut`, until the bound ends.

Work whose length the run does not control — a fleet recycle roll,
which waits each target's announced drain — reads :func:`run_bound` and carries itself
somewhere no such bound cuts it. The bound tells such work when the run ends
(:meth:`RunBound.seconds_left`) and takes the work the run owes at its exit
(:meth:`RunBound.once_ended`), which :func:`bounded_run` runs after the run's body returned,
raised or was cancelled. Homed in kit so both the skeleton that reads it and the execution
backends below the skeleton (which never import tai42-skeleton) can set it.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Final

logger = logging.getLogger(__name__)

#: The seconds a run cut for time has left to handle its own failure; half of a bound shorter than twice this.
CUT_HANDLING_SECONDS: Final = 3.0

_run_bound: ContextVar["RunBound | None"] = ContextVar("tai42_run_bound", default=None)


class RunBound:
    """When a run is cut and the latest it ends, fixed when it started, and the work it owes at its exit."""

    def __init__(self, seconds: float, *, within: "RunBound | None" = None) -> None:
        """Fix the bound ``seconds`` from now, and its cut ahead of it (``time.monotonic()`` instants).

        ``within`` is the bound of the run this one is a part of: what is owed here is owed there.
        """
        self.seconds = seconds
        self.handling_seconds = min(CUT_HANDLING_SECONDS, seconds / 2)
        self.ends_at = time.monotonic() + seconds
        self.cuts_at = self.ends_at - self.handling_seconds
        self._within = within
        self._cut: asyncio.Timeout | None = None
        self._end: asyncio.Timeout | None = None
        self._holds = 0
        self._held_cut_at: float | None = None
        self._task: asyncio.Task[None] | None = None
        self._cancels_before = 0
        self._owed: list[Callable[[], Awaitable[None]]] = []
        self._settled = False

    def seconds_left(self) -> float:
        """The seconds left before the bound ends; ``0.0`` once it has passed.

        After the cut they are what is left of the handling window.
        """
        return max(0.0, self.ends_at - time.monotonic())

    def timed_out(self) -> bool:
        """Whether the bound cut the run, or ended it while its cut was held: its time is spent.

        ``True`` from the cut on, so a run reads it while the cut's ``CancelledError`` unwinds
        through it, and may handle that cancellation until the bound ends. Only the bound's own
        clock sets it: a cancellation from anywhere else leaves it ``False``.
        """
        return self._expired_clocks() > 0

    def cancelled_elsewhere(self) -> bool:
        """Whether something other than a time bound cancelled the run: a caller that left, a shutdown.

        Independent of :meth:`timed_out`, since both can have happened: a run that handles its
        cut reads here whether it was also told to stop.
        """
        if self._task is None:
            return False
        by_time = self._expired_clocks()
        around = self._within
        while around is not None:
            by_time += around._expired_clocks()
            around = around._within
        return self._task.cancelling() - self._cancels_before > by_time

    def _arm(self, cut: asyncio.Timeout, end: asyncio.Timeout) -> None:
        """Take the clocks that cancel the current task for this bound, and the cancels it already had."""
        self._cut, self._end = cut, end
        self._task = asyncio.current_task()
        self._cancels_before = self._task.cancelling() if self._task is not None else 0

    def _expired_clocks(self) -> int:
        """How many of this bound's clocks ran out; each cancelled the run once."""
        return sum(clock is not None and clock.expired() for clock in (self._cut, self._end))

    def _hold(self) -> None:
        """Hold the cut off, here and in the run this one is a part of; the first of several holds stops the clock."""
        if self._within is not None:
            self._within._hold()
        self._holds += 1
        if self._holds == 1 and self._cut is not None and not self._settled and not self.timed_out():
            self._held_cut_at = self._cut.when()
            self._cut.reschedule(None)

    def _release(self) -> None:
        """Let go of one hold; the last one starts the clock again.

        A cut that came due meanwhile lands half way through what is left of the bound: a run on
        its way out leaves with its own result, and one that goes on is still cut in time to
        handle it. It never lands after the cut of the run this one is a part of, which would
        cancel this one with its own time not yet read as spent.
        """
        if self._within is not None:
            self._within._release()
        self._holds -= 1
        if self._holds == 0 and self._held_cut_at is not None:
            if self._cut is not None and not self._settled and not self.timed_out():
                self._cut.reschedule(self._resumed_cut_at(self._held_cut_at))
            self._held_cut_at = None

    def _resumed_cut_at(self, held_cut_at: float) -> float:
        """When a cut held since before ``held_cut_at`` lands once it is let go (a loop time)."""
        now = asyncio.get_running_loop().time()
        if held_cut_at > now:
            return held_cut_at
        half_way = now + self.seconds_left() / 2
        around = self._within._cut.when() if self._within is not None and self._within._cut is not None else None
        return half_way if around is None else min(half_way, around)

    def once_ended(self, work: Callable[[], Awaitable[None]]) -> None:
        """Owe ``work`` once the run has ended: :func:`bounded_run` awaits it at its exit.

        The run has ended whether its body returned, raised or was cancelled. Work owed to the
        bound of a part of a run is owed at the whole run's exit.

        Raises ``RuntimeError`` once the run's exit began settling what it owed — from a task
        that copied the bound and outlived the run, or from owed work itself — since work owed
        then would never run.
        """
        if self._within is not None:
            self._within.once_ended(work)
            return
        if self._settled:
            raise RuntimeError(
                "the bounded run has already settled the work it owed at its exit: work owed to it now would never run"
            )
        self._owed.append(work)

    async def _settle(self) -> None:
        """Await every owed work in registration order; raise what failed once each has run.

        From its start, no more work can be owed (:meth:`once_ended`). One failure is raised as
        it is; several are raised together in an ``ExceptionGroup``.
        """
        self._settled = True
        failures: list[Exception] = []
        for work in self._owed:
            try:
                await work()
            except Exception as failure:
                failures.append(failure)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("the work a bounded run owed at its exit failed", failures)


@asynccontextmanager
async def _cut_for_time(bound: RunBound) -> AsyncIterator[None]:
    """Cut the body at ``bound``'s cut and end it at the bound; log how a cut run ended."""
    own_result = True
    cancelled = False
    end = asyncio.timeout(bound.seconds)
    try:
        async with end, asyncio.timeout(bound.seconds - bound.handling_seconds) as cut:
            bound._arm(cut, end)
            try:
                yield
            except asyncio.CancelledError:
                own_result = False
                raise
    except asyncio.CancelledError:
        cancelled = True
        raise
    except TimeoutError as expired:
        if own_result:
            raise
        raise TimeoutError(f"the run exceeded its {bound.seconds:g}s time budget") from expired.__cause__
    finally:
        if bound.timed_out():
            if own_result:
                ended = "handled: the run ended with its own result"
            elif cancelled:
                ended = "cancelled while handling the cut"
            elif end.expired():
                ended = f"ended: its handling overran the {bound.handling_seconds:.3g}s window"
            else:
                ended = "unhandled: ended at the cut"
            logger.warning("run cut at its %.3gs bound (%s)", bound.seconds, ended)


@asynccontextmanager
async def bounded_run(seconds: float) -> AsyncIterator[RunBound]:
    """Run the scope as a bounded run ending ``seconds`` from now; yield its :class:`RunBound`.

    A body still running at the bound's cut is cancelled there. What leaves the scope is then
    the body's own error or value when it handled the cut, else a ``TimeoutError`` naming the
    budget, caused by the body's cancellation: at the cut when the body let the cancellation
    through, at the bound's end when its handling was still going. :meth:`RunBound.timed_out`
    tells that ``TimeoutError`` from one the body's own work raised before the cut. One warning
    line says how a cut run ended.

    At the exit — after the body returned or raised, cancellation included — the work the run
    owes is awaited in registration order, outside the bound's clocks, then the bound is reset.
    A raise from that work propagates out of the scope, with the run's own error, when it
    raised, as its context.

    A scope inside a bounded run can only tighten it: one that would be cut sooner has its own
    bound, cut the same way, and any other yields the run's own and arms nothing. Either way the
    work owed inside it runs at the whole run's exit, never an inner scope's.
    """
    outer = _run_bound.get()
    bound = RunBound(seconds, within=outer)
    if outer is not None and bound.cuts_at >= outer.cuts_at:
        yield outer
        return
    token = _run_bound.set(bound)
    try:
        async with _cut_for_time(bound):
            yield bound
    finally:
        try:
            await bound._settle()
        finally:
            _run_bound.reset(token)


def run_bound() -> RunBound | None:
    """The bound the current context runs under, else ``None`` (an unbounded run)."""
    return _run_bound.get()


@contextmanager
def hold_cut() -> Iterator[None]:
    """Hold off the cut of the run around the block, so what a run does at its end is not cut half way.

    For work a run cut for time would do in its handling window anyway: handling a failure it
    already has, and committing what it leaves behind. The bound's end is never held, so the
    block has until then at the latest. A cut that came due meanwhile lands half way through the
    time left once the last holder lets go. Does nothing outside a bounded run, and once the run was cut.
    """
    bound = _run_bound.get()
    if bound is None:
        yield
        return
    bound._hold()
    try:
        yield
    finally:
        bound._release()
