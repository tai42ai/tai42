"""The take of a key under a claim, whose claim is ended again where its answer is lost.

A take that fails, or is cut, may have landed: its row then stands under a claim no holder renews, and holds the
key until the claim lapses.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from tai42_contract.sandbox import SandboxError

from tai42_kit.utils.uncancellable_wait import finish_after_failure, wait_through_cancellation


async def take_or_give_back[T](
    take: Awaitable[T], *, give_back: Callable[[], Awaitable[object]], timeout_seconds: float, what: str
) -> tuple[T, asyncio.CancelledError | None]:
    """Run ``take``, which is ``what``, through every cancellation; its answer and the first cancellation met.

    A take that raises, or is cut at ``timeout_seconds``, has no answer: ``give_back`` ends what it may have
    written, cut at ``timeout_seconds`` too, and the cancellation met is raised, or else the take's failure.
    """
    task = asyncio.ensure_future(take)
    cancelled = await wait_through_cancellation(task, until=asyncio.get_running_loop().time() + timeout_seconds)
    if not task.cancelled() and task.exception() is None:
        return task.result(), cancelled
    failure = None if task.cancelled() else task.exception()
    if cancelled is not None and failure is not None:
        cancelled.add_note(f"{what} failed: {failure!r}")
    failed = cancelled or failure or SandboxError(f"{what} did not end within {timeout_seconds} s")
    return await finish_after_failure(give_back(), failed, timeout_seconds=timeout_seconds, what=f"the end of {what}")
