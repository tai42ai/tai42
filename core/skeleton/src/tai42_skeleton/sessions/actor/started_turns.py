"""The input routes of this worker waiting on the turn their input's command starts.

A route expects its answer before the write that makes its command visible commits, so whichever holder of this
worker executes the command answers it, however early. An answer no route expects is not kept. The holder's drain
answers the routes of a session it is about to act past: their inputs are queued behind its act.
"""

from __future__ import annotations

import asyncio
from typing import NamedTuple


class _Expected(NamedTuple):
    session_id: str
    started: asyncio.Future[int | None]


_EXPECTED: dict[int, _Expected] = {}


def expect_started(session_id: str, command_id: int) -> asyncio.Future[int | None]:
    """The answer to ``session_id``'s input command ``command_id``: its turn's number, or ``None`` if none started."""
    future: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()
    _EXPECTED[command_id] = _Expected(session_id, future)
    return future


def answer_started(command_id: int, turn: int | None) -> None:
    """Answer the route expecting ``command_id``, where one does."""
    expected = _EXPECTED.pop(command_id, None)
    if expected is not None and not expected.started.done():
        expected.started.set_result(turn)


def answer_queued_behind(session_id: str, command_id: int | None) -> None:
    """Answer ``None`` to every route expecting an input of ``session_id`` but ``command_id``'s.

    The holder acts on ``command_id``, or with ``None`` on work of its own, and those inputs are queued behind it.
    """
    behind = [
        waiting
        for waiting, expected in _EXPECTED.items()
        if expected.session_id == session_id and waiting != command_id
    ]
    for waiting in behind:
        answer_started(waiting, None)


def forget_started(command_id: int) -> None:
    """Stop expecting the answer to ``command_id``."""
    _EXPECTED.pop(command_id, None)


__all__ = ["answer_queued_behind", "answer_started", "expect_started", "forget_started"]
