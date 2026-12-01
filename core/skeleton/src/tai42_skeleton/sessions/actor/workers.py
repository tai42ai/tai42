"""This worker's holders: the hold a sender tries after its command, and the task that holds the session.

A sender commits its command's row, then tries the hold: where it takes it, this worker holds the
session and runs its holder; where another holds it, the command waits for that holder.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import Final

from tai42_skeleton.operations.sessions.kind_registry import installed_kind
from tai42_skeleton.operations.sessions.pinned_template import template_at
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.holder import Holder, new_holder_token
from tai42_skeleton.sessions.queue import release_hold, take_hold
from tai42_skeleton.sessions.store import read_record

logger = logging.getLogger(__name__)

_HOLDERS: Final[dict[str, tuple[Holder, asyncio.Task[None]]]] = {}


class KindNotInstalledError(RuntimeError):
    """A session whose kind no installed plugin registers cannot be held."""


def held_here(session_id: str) -> Holder | None:
    """The holder this worker runs for ``session_id``, if any."""
    entry = _HOLDERS.get(session_id)
    if entry is None or entry[1].done():
        return None
    return entry[0]


async def hold_and_serve(session_id: str) -> Holder | None:
    """Take the session's hold and start its holder on this worker; ``None`` where another holds it."""
    running = held_here(session_id)
    if running is not None:
        running.poke()
        return running
    token = new_holder_token()
    if not await take_hold(session_id, token):
        return None
    record = await read_record(session_id)
    if record is None:
        return None
    installed = installed_kind(record.kind)
    if installed is None:
        await release_hold(session_id, token)
        raise KindNotInstalledError(f"session {session_id}: kind {record.kind} is not registered")
    template = await template_at(record.agent, record.agent_version)
    holder = Holder(
        HeldSession(session_id=session_id, token=token, kind=installed.kind, template=template, record=record)
    )
    _serve(holder)
    return holder


def forked_holder(held: HeldSession) -> Holder:
    """The holder of a session a fork of another held here opens: it continues that hold, nothing lost under it."""
    return Holder(held, continued=True)


def serve_continued(holder: Holder) -> None:
    """Run ``holder`` here from the moment the hold it continues hands it the session."""
    _serve(holder)


def _serve(holder: Holder) -> None:
    session_id = holder.held.session_id
    # The holder belongs to no request: it runs in a context of its own, never the sender's identity or door.
    task = asyncio.create_task(holder.run(), name=f"tai-session-holder-{session_id}", context=contextvars.Context())
    _HOLDERS[session_id] = (holder, task)
    task.add_done_callback(lambda done: _forget(session_id, done))


def _forget(session_id: str, task: asyncio.Task[None]) -> None:
    entry = _HOLDERS.get(session_id)
    if entry is not None and entry[1] is task:
        del _HOLDERS[session_id]
    if not task.cancelled() and task.exception() is not None:
        logger.error("session %s: its holder failed", session_id, exc_info=task.exception())


async def stop_holders() -> None:
    """Stop every holder of this worker; each lease lapses and the next taker reattaches."""
    tasks = [task for _, task in _HOLDERS.values()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


__all__ = [
    "KindNotInstalledError",
    "forked_holder",
    "held_here",
    "hold_and_serve",
    "serve_continued",
    "stop_holders",
]
