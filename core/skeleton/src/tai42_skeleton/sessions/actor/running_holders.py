"""This worker's running holders: each session's holder task, started here, looked up and stopped.

The worker's stop tells each holder, waits for their tasks side by side up to ``TAI_SESSIONS_STOP_SECONDS`` from its
word, then cancels the tasks still running and waits for their ends; a holder served while the stop runs is told as
it starts.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import TYPE_CHECKING, Final

from tai42_skeleton.sessions.settings import sessions_settings

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

logger = logging.getLogger(__name__)

_HOLDERS: Final[dict[str, tuple[Holder, asyncio.Task[None]]]] = {}

#: Whether this worker's stop is running: a holder served meanwhile is told at once.
_stopping = False


def held_here(session_id: str) -> Holder | None:
    """The holder this worker runs for ``session_id``, if any."""
    entry = _HOLDERS.get(session_id)
    if entry is None or entry[1].done():
        return None
    return entry[0]


def serve(holder: Holder) -> None:
    """Run ``holder`` on this worker; its hold has begun when this returns."""
    session_id = holder.held.session_id
    if _stopping:
        holder.stop()
    # The holder belongs to no request: it runs in a context of its own, never the sender's identity or door. It
    # starts eagerly: a task cancelled before its first step runs nothing of its body, so the hold is in ``run``,
    # whose own cleanup settles its end, before anyone can cancel the task.
    task = asyncio.Task(
        holder.run(),
        loop=asyncio.get_running_loop(),
        name=f"tai-session-holder-{session_id}",
        context=contextvars.Context(),
        eager_start=True,
    )
    _HOLDERS[session_id] = (holder, task)
    task.add_done_callback(lambda done: _forget(session_id, done))


def _forget(session_id: str, task: asyncio.Task[None]) -> None:
    entry = _HOLDERS.get(session_id)
    if entry is not None and entry[1] is task:
        del _HOLDERS[session_id]
    if not task.cancelled() and task.exception() is not None:
        logger.error("session %s: its holder failed", session_id, exc_info=task.exception())


def _running() -> dict[asyncio.Task[None], str]:
    return {task: session_id for session_id, (_, task) in _HOLDERS.items() if not task.done()}


async def stop_holders() -> None:
    """Stop every holder of this worker; each lease lapses and the next taker reattaches.

    Each holder ends its hold between its acts; past the bound the task of each one still holding is cancelled, a
    lost holder, its end still waiting for its turn's cleanup, its bridge calls and its acts in flight.
    """
    global _stopping
    _stopping = True
    try:
        for holder, _ in list(_HOLDERS.values()):
            holder.stop()
        bound = sessions_settings().stop_seconds
        loop = asyncio.get_running_loop()
        deadline = loop.time() + bound
        seen: set[asyncio.Task[None]] = set()
        while running := _running():
            seen.update(running)
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.wait(set(running), timeout=remaining)
        for task, session_id in _running().items():
            logger.warning(
                "session %s: its holder still held past TAI_SESSIONS_STOP_SECONDS (%s); its task is ended",
                session_id,
                bound,
            )
            task.cancel()
        await asyncio.gather(*seen, return_exceptions=True)
    finally:
        _stopping = False


__all__ = ["held_here", "serve", "stop_holders"]
