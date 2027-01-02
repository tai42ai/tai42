"""How a test treats time: its waits, the window it watches, and the clock it measures on.

Its waits are for what it caused; the window is how long an event it must not see is watched for.

A wait for something the test caused polls up to one generous bound, ``WAIT_TIMEOUT_S``, so it fails only
on a hang. A verdict on a duration the product keeps runs on a virtual clock, where the duration is exact
whatever the host's speed.
"""

from __future__ import annotations

import asyncio
import functools
import selectors
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import Any, override
from unittest.mock import patch

__all__ = [
    "STAYS_CLEAR_S",
    "WAIT_TIMEOUT_S",
    "VirtualClockEventLoop",
    "condition_holds_within_bound",
    "condition_holds_within_bound_blocking",
    "in_virtual_time",
    "park_until",
    "park_until_blocking",
    "park_until_first_done",
    "poll_until",
    "poll_until_blocking",
    "run_on_virtual_clock",
    "wait_reached",
]

# The seconds at which a timed wait for something the test caused fails. Such a wait returns as soon
# as it happens, so the bound costs a passing test nothing; it stands well above a run on a loaded
# host and below the suite's per-test timeout.
WAIT_TIMEOUT_S = 60

# The seconds an event the test must NOT see is watched for (``assert not fired.wait(STAYS_CLEAR_S)``). Every state the
# test asserts around the watch holds from before it, so a slower host only shortens the watch and never lengthens it.
# A watch is not a wait for something the test caused: that takes WAIT_TIMEOUT_S.
STAYS_CLEAR_S = 0.2

_POLL_INTERVAL_S = 0.01


async def condition_holds_within_bound(predicate: Callable[[], bool | Awaitable[bool]]) -> bool:
    """Ask ``predicate`` every 10 ms; whether it answered true before ``WAIT_TIMEOUT_S`` passed."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        answer = predicate()
        if not isinstance(answer, bool):
            answer = await answer
        if answer:
            return True
        await asyncio.sleep(_POLL_INTERVAL_S)
    return False


async def poll_until(predicate: Callable[[], bool | Awaitable[bool]]) -> None:
    """Ask ``predicate`` every 10 ms until it answers true; raise when ``WAIT_TIMEOUT_S`` passes first.

    Raises:
        AssertionError: ``predicate`` did not answer true within ``WAIT_TIMEOUT_S``.
    """
    if not await condition_holds_within_bound(predicate):
        raise AssertionError(f"condition not met within {WAIT_TIMEOUT_S}s")


async def wait_reached(event: asyncio.Event, what: str) -> None:
    """Wait for ``event``; raise when ``WAIT_TIMEOUT_S`` passes first, naming ``what`` never happened.

    Raises:
        AssertionError: ``event`` was not set within ``WAIT_TIMEOUT_S``.
    """
    try:
        await asyncio.wait_for(event.wait(), WAIT_TIMEOUT_S)
    except TimeoutError:
        raise AssertionError(f"{what} was never reached within {WAIT_TIMEOUT_S}s") from None


def condition_holds_within_bound_blocking(predicate: Callable[[], bool]) -> bool:
    """:func:`condition_holds_within_bound` for a caller off any event loop: it blocks the thread between asks."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(_POLL_INTERVAL_S)
    return False


def poll_until_blocking(predicate: Callable[[], bool]) -> None:
    """:func:`poll_until` for a caller off any event loop: it blocks the thread between asks.

    Raises:
        AssertionError: ``predicate`` did not answer true within ``WAIT_TIMEOUT_S``.
    """
    if not condition_holds_within_bound_blocking(predicate):
        raise AssertionError(f"condition not met within {WAIT_TIMEOUT_S}s")


async def park_until(released: asyncio.Event) -> None:
    """A stand-in's park: wait on ``released`` with no bound, as the product's own primitive would.

    The test that parked it releases it, or cancels it; a test's wait for something it caused is :func:`wait_reached`.
    """
    await released.wait()


def park_until_blocking(released: threading.Event) -> None:
    """:func:`park_until` for a stand-in on a worker thread."""
    released.wait()


async def park_until_first_done(tasks: Iterable[asyncio.Future[Any]]) -> set[asyncio.Future[Any]]:
    """A stand-in's park on the first of ``tasks`` to end, with no bound, as the product's own race would.

    Returns the tasks that ended.
    """
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    return done


class _Clock:
    """The loop's virtual time, in seconds, moved forward only by the selector's jumps."""

    def __init__(self) -> None:
        self.now = 0.0


class _JumpingSelector(selectors.DefaultSelector):
    """A selector that, instead of waiting ``timeout`` seconds for I/O, advances the virtual clock by it.

    It polls its descriptors without waiting first, so ready I/O (the loop's own wake-up
    pipe included) is served before any jump. With no timer scheduled (``timeout is None``)
    it waits for real I/O, as there is no deadline to jump to.
    """

    def __init__(self, clock: _Clock) -> None:
        super().__init__()
        self._clock = clock

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        ready = super().select(0)
        if ready:
            return ready
        if timeout is None:
            return super().select(None)
        self._clock.now += timeout
        return []


class VirtualClockEventLoop(asyncio.SelectorEventLoop):
    """A selector event loop whose ``time()`` is virtual and jumps to each timer's deadline when idle.

    ``loop.time()`` starts at zero and moves only when every task is blocked on a timer, straight to
    that timer's deadline, so a sleep of 0.8 s takes exactly 0.8 s of loop time and no host time.
    The loop jumps only when no callback is ready and no I/O is pending: a wait on a thread or a
    socket cannot be fast-forwarded, as a pending timer would fire first.
    """

    def __init__(self) -> None:
        """Start the loop's clock at zero."""
        self._clock = _Clock()
        super().__init__(_JumpingSelector(self._clock))

    def time(self) -> float:
        """The loop's virtual time, in seconds."""
        return self._clock.now

    @override
    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        """Join the default executor's threads with no bound on the loop's clock.

        The join is a wait on threads, so a bound on the virtual clock would pass before it ends; ``timeout`` is
        not read, and the join is bounded on the host clock by the test's own timeout.
        """
        await super().shutdown_default_executor(None)


def run_on_virtual_clock(scenario: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Run ``scenario`` to completion on a fresh :class:`VirtualClockEventLoop`."""
    with asyncio.Runner(loop_factory=VirtualClockEventLoop) as runner:
        runner.run(scenario())


def in_virtual_time[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    """Run the async ``test`` on the virtual clock loop, with ``time.time`` and ``time.monotonic`` on that clock too.

    Everything on the loop's timers and everything that reads ``time.time`` or ``time.monotonic``
    through the ``time`` module then shares one clock, which moves only by the waits made on it,
    whatever the host's speed. A clock imported by name (``from time import monotonic``) keeps the
    host's time.
    """

    @functools.wraps(test)
    def _run(*args: P.args, **kwargs: P.kwargs) -> None:
        async def _scenario() -> None:
            loop = asyncio.get_running_loop()
            started = time.time()
            with (
                patch.object(time, "time", lambda: started + loop.time()),
                patch.object(time, "monotonic", loop.time),
            ):
                await test(*args, **kwargs)

        run_on_virtual_clock(_scenario)

    return _run
