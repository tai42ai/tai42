"""Waits for something the test caused, each failing only at a bound a hang reaches."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

# The seconds at which a timed wait for something the test caused fails. Such a wait returns as soon
# as it happens, so the bound costs a passing test nothing; it stands well above a run on a loaded
# host and below the suite's per-test timeout.
WAIT_TIMEOUT_S = 60


async def poll_until(predicate: Callable[[], bool | Awaitable[bool]]) -> None:
    """Ask ``predicate`` every 10 ms until it answers true; raise when ``WAIT_TIMEOUT_S`` passes first."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        answer = predicate()
        if not isinstance(answer, bool):
            answer = await answer
        if answer:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"condition not met within {WAIT_TIMEOUT_S}s")


def poll_until_blocking(predicate: Callable[[], bool]) -> None:
    """:func:`poll_until` for a caller off any event loop: it blocks the thread between asks."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"condition not met within {WAIT_TIMEOUT_S}s")
