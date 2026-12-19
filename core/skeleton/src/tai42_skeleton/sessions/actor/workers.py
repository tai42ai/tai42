"""The hold a sender tries after its command.

A sender commits its command's row, then tries the hold: where it takes it, this worker holds the
session and runs its holder; where another holds it, the command waits for that holder. A sender takes
only a session whose kind this worker serves. A holder of this worker that is releasing is waited out:
released, the sender takes the hold anew. The hold is taken and its holder served only on the serving loop;
elsewhere the command waits for its holder or for the walk.
"""

from __future__ import annotations

import logging

from tai42_skeleton.sessions.actor.held import HeldSession, Hold
from tai42_skeleton.sessions.actor.holder import Holder, new_holder_token
from tai42_skeleton.sessions.actor.running_holders import held_here, serve
from tai42_skeleton.sessions.kind_registry import installed_kind
from tai42_skeleton.sessions.pinned_template import template_at
from tai42_skeleton.sessions.queue import take_hold
from tai42_skeleton.sessions.store import read_record

logger = logging.getLogger(__name__)

#: The kinds this worker has told missing: each is told once.
_kinds_told_missing: set[str] = set()


async def hold_and_serve(session_id: str) -> Holder | None:
    """Take the session's hold and start its holder on this worker; ``None`` where it does not run the command now.

    ``None`` where another holds the session, or where this worker lacks the session's kind, told once per kind: the
    command waits for a worker that serves it. ``None`` off the serving loop, whose holder would end with the loop:
    the command waits for its holder or for the walk. The record and the template the holder starts on are read under
    the hold, so no holder starts on a version another changed between a read and the take.
    """
    from tai42_skeleton.app.instance import on_serving_loop

    if not on_serving_loop():
        return None
    running = held_here(session_id)
    if running is not None and await running.holds():
        running.poke()
        return running
    before_the_take = await read_record(session_id)
    if before_the_take is None:
        return None
    installed = installed_kind(before_the_take.kind)
    if installed is None:
        if before_the_take.kind not in _kinds_told_missing:
            _kinds_told_missing.add(before_the_take.kind)
            logger.warning(
                "session %s: kind %s is not installed on this worker; the commands of its sessions wait for a worker "
                "that serves it",
                session_id,
                before_the_take.kind,
            )
        return None
    token = new_holder_token()
    if not await take_hold(session_id, token):
        return None
    record = await read_record(session_id)
    if record is None:
        return None
    template = await template_at(record.agent, record.agent_version)
    holder = Holder(
        HeldSession(session_id=session_id, hold=Hold(token), kind=installed.kind, template=template, record=record)
    )
    serve(holder)
    return holder


__all__ = ["hold_and_serve"]
