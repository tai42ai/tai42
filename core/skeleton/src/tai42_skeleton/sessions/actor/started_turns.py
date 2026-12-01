"""The input routes of this worker waiting on the turn their input's command starts.

A route expects its answer before the write that makes its command visible commits, so whichever holder of this
worker executes the command answers it, however early. An answer no route expects is not kept.
"""

from __future__ import annotations

import asyncio

_EXPECTED: dict[int, asyncio.Future[int | None]] = {}


def expect_started(command_id: int) -> asyncio.Future[int | None]:
    """The answer to the input command ``command_id``: its turn's number, or ``None`` where it did not start one."""
    future: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()
    _EXPECTED[command_id] = future
    return future


def answer_started(command_id: int, turn: int | None) -> None:
    """Answer the route expecting ``command_id``, where one does."""
    future = _EXPECTED.pop(command_id, None)
    if future is not None and not future.done():
        future.set_result(turn)


def forget_started(command_id: int) -> None:
    """Stop expecting the answer to ``command_id``."""
    _EXPECTED.pop(command_id, None)


__all__ = ["answer_started", "expect_started", "forget_started"]
