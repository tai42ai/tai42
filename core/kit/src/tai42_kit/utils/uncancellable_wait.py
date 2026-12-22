"""Cleanup work that a cancellation of the caller does not cut short.

Cleanup that must finish once a call has failed or was cancelled (a kill, a teardown, the close of
what the call opened) runs as its own task, awaited through
:func:`wait_through_cancellation`, cut at the cleanup's deadline where it has one.
:func:`finish_through_cancellation` runs such work to its end, then raises the first cancellation met.
:func:`finish_after_failure` runs such work, cut at its timeout, once the caller failed or was
cancelled, and then raises the first cancellation met, else the caller's failure, with what the
work did noted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any, NoReturn

import anyio


async def wait_through_cancellation(
    task: asyncio.Future[Any], *, until: float | None = None
) -> asyncio.CancelledError | None:
    """Wait for ``task`` to end, through every cancellation of the caller; return the first one, or ``None``.

    With ``until`` (a loop time), the task still running then is cancelled and its end awaited.

    ``asyncio.wait`` never cancels the task it waits on nor raises the task's own error, so the
    task runs to its end and its outcome stays on it for the caller to read. Once the caller is
    cancelled the wait goes on inside a shielded anyio scope (an anyio cancel scope re-delivers its
    cancellation at every wake-up, so a plain re-await would end at once) and through every further
    plain asyncio cancel. The caller re-raises the returned cancellation, or a cancellation of its
    own, once it has read the task's outcome.
    """
    timer = None if until is None else asyncio.get_running_loop().call_at(until, task.cancel)
    try:
        await asyncio.wait([task])
    except asyncio.CancelledError as cancelled:
        with anyio.CancelScope(shield=True):
            while not task.done():
                try:
                    await asyncio.wait([task])
                except asyncio.CancelledError:
                    # A further plain asyncio cancel: the task's cancel count keeps it, and the
                    # wait goes on until the work ends.
                    continue
        return cancelled
    finally:
        if timer is not None:
            timer.cancel()
    return None


async def finish_through_cancellation[T](work: Awaitable[T], *, what: str) -> T:
    """Run ``work`` to its end through every cancellation of the caller; return its result.

    The first cancellation met is raised once ``work`` has ended, a failure of ``work`` noted on it; with none met,
    the failure of ``work`` is raised as it is.
    """
    task = asyncio.ensure_future(work)
    cancelled = await wait_through_cancellation(task)
    if cancelled is not None:
        if not task.cancelled() and (failure := task.exception()) is not None:
            cancelled.add_note(f"{what} failed: {failure!r}")
        raise cancelled
    return task.result()


async def finish_after_failure(
    work: Awaitable[object], failed: BaseException, *, timeout_seconds: float, what: str
) -> NoReturn:
    """Run ``work`` through every cancellation, cut at ``timeout_seconds``, ``failed`` having ended the caller.

    Then the first cancellation is raised — ``failed`` where it is one, else one met during the
    work, ``failed`` noted on it — else ``failed``; a work cut at the deadline or that raised is
    noted on what is raised.
    """
    task = asyncio.ensure_future(work)
    met = await wait_through_cancellation(task, until=asyncio.get_running_loop().time() + timeout_seconds)
    if isinstance(failed, asyncio.CancelledError) or met is None:
        raised = failed
    else:
        raised = met
        raised.add_note(f"{what} follows a failure: {failed!r}")
    if task.cancelled():
        raised.add_note(f"{what} was cut at {timeout_seconds} s")
    elif (error := task.exception()) is not None:
        raised.add_note(f"{what} failed: {error!r}")
    raise raised
