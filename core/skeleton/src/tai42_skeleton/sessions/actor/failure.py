"""The session's failure: one ``session.failed`` marking one failure, written in the holder's one fenced write.

The write ends, beside it, what the failing step served (``ending``): an input's drop, an open's
command done, a rewind's or an engine turn's command unapplied. The compute is ended first, its
disks kept, and the open work is closed as lost in the same write. A session a fork is opening fails
with its source's ``error`` under the same code and message: a fork's two logs carry one code.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tai42_skeleton.sessions.actor.compute import end_compute
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.log import newest_event
from tai42_skeleton.sessions.queue import Command
from tai42_skeleton.sessions.writes import SessionWrite

#: What the failing step served, ended in the failure's write.
Ending = Callable[[SessionWrite], Awaitable[None]]


def command_done(command: Command, token: str) -> Ending:
    """The ending that takes the command, where it is not yet, and marks it done."""

    async def ending(write: SessionWrite) -> None:
        await write.take(command.id, token)
        await write.done(command.id)

    return ending


async def nothing_more(write: SessionWrite) -> None:
    """The ending of a step that served nothing more: a take-over, a between-turn refresh."""
    return


async def close_open_work(held: HeldSession, write: SessionWrite, cause: str) -> None:
    """Close every open work id as lost under ``cause``, each event stamped with its work's turn."""
    record = await held.reread(write)
    for work_id, turn in record.open_work.items():
        await write.append(held.session_id, turn, "background.lost", {"work_id": work_id, "cause": cause})
    if record.open_work:
        await write.set(held.session_id, open_work={}, last_work_at=await write.now())


async def fail_session(held: HeldSession, code: str, message: str, ending: Ending = nothing_more) -> None:
    """End the compute with its disks kept and write ``session.failed {code, message}`` with ``ending``."""
    await end_compute(held, remove_disks=False)
    async with held.fenced() as write:
        await close_open_work(held, write, "failed")
        await write.append(held.session_id, 0, "session.failed", {"code": code, "message": message})
        await write.set(held.session_id, state="failed")
        if held.held_under is not None:
            await write.append(held.held_under, 0, "error", {"code": code, "message": message})
        await ending(write)
    await held.reread()


async def failed_code(held: HeldSession) -> str:
    """The code of the session's newest ``session.failed``: the failure a step that failed just wrote."""
    failed = await newest_event(held.session_id, "session.failed")
    if failed is None:
        raise LookupError(f"session {held.session_id} has no session.failed")
    return str(failed.data["code"])


__all__ = ["Ending", "close_open_work", "command_done", "fail_session", "failed_code", "nothing_more"]
