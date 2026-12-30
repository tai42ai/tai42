"""The end of a session and of its compute: the close, the expire, the sleep and the retention's remove.

A shutdown's failure on a session that has ended is the owner's notification and then
``kind.shutdown_failed``, both written before the step that takes the compute down; on a session
that has not ended (a sleep, a version move, the engine's end between turns) it fails the session.
A provider's, a kind's or the sink's error on one of these commands is the ``error`` event alone,
the session left as it was for the next walk.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import WithdrawCause
from tai42_contract.sessions import SESSION_KIND
from tai42_kit.utils.error_text import error_text, failure_text

from tai42_skeleton.channels.notifications_sink import NotificationSubject, record_notification
from tai42_skeleton.sessions.actor.compute import end_compute, running_handle, sleep_compute
from tai42_skeleton.sessions.actor.engine import shutdown_engine
from tai42_skeleton.sessions.actor.failure import (
    Ending,
    close_open_work,
    command_done,
    leave_unapplied,
    write_error,
    write_kind_failure,
)
from tai42_skeleton.sessions.actor.input_drop import dropping
from tai42_skeleton.sessions.actor.turn_stop import stop_turn
from tai42_skeleton.sessions.ended import ENDED_STATES
from tai42_skeleton.sessions.idle import is_idle
from tai42_skeleton.sessions.inputs import inputs_with_attachments, release_input_media
from tai42_skeleton.sessions.log import newest_event
from tai42_skeleton.sessions.open_work import CLOSE_REFUSED, open_work_refusal
from tai42_skeleton.sessions.queue import Command, pending_commands
from tai42_skeleton.sessions.retention import retention_seconds
from tai42_skeleton.sessions.streams import delete_session_streams
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.held import HeldSession
    from tai42_skeleton.sessions.actor.holder import Holder

#: The namespace of a session end's notification id: one record per session, end and addressee.
_NOTIFICATION_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "tai42:sessions")


def _removal_after(held: HeldSession, ended_at: datetime) -> datetime:
    """When the held session, ended at ``ended_at``, is removed."""
    return ended_at + timedelta(seconds=retention_seconds(held))


def _removal_at_end(held: HeldSession, now: datetime, ended_at: datetime) -> datetime:
    """When the held session, ending at ``ended_at``, is removed: at a removal already due, else past its retention."""
    removal_at = held.record.removal_at
    if removal_at is not None and removal_at <= now:
        return removal_at
    return _removal_after(held, ended_at)


async def _owner_notified(holder: Holder, end: str, failure: str) -> None:
    """Tell the owner the shutdown's ``failure`` at ``end``, then log ``kind.shutdown_failed``; one text in both."""
    cause = failure_text(failure)
    record = holder.held.record
    if end == "closed":
        text = f"Your session {record.id} ({record.agent}) was closed; its engine's shutdown failed: {cause}."
    else:
        removal = record.removal_at or _removal_after(holder.held, record.expires_at)
        text = (
            f"Your session {record.id} ({record.agent}) has ended; its engine's shutdown failed: {cause}. "
            f"Its disks are kept as they are until {removal.isoformat()}, or until you close it."
        )
    notification_id = str(uuid.uuid5(_NOTIFICATION_NAMESPACE, f"{record.id}:{end}:{record.owner}"))
    subject = NotificationSubject.record(SESSION_KIND.key, record.id, owner=record.owner)
    await record_notification(text, subject=subject, notification_id=notification_id)
    async with holder.held.fenced() as write:
        await write.append(holder.held.session_id, 0, "kind.shutdown_failed", {"cause": cause})


async def shutdown_engine_between_turns(holder: Holder, ending: Ending) -> bool:
    """``kind.shutdown`` with no turn running, its failure read by the one predicate; ``True`` where the step goes on.

    On a session that has not ended a failure fails the session with ``ending``, ``False``; on one that has ended it is
    the owner's notification and ``kind.shutdown_failed``, written before the step that takes the compute down, and the
    step goes on as after a clean shutdown.
    """
    held = holder.held
    failure = await shutdown_engine(held, holder.runtime)
    if failure is None:
        return True
    async with held.fenced() as write:
        if await write_kind_failure(held, write, "shutdown_failed", failure, ending):
            return False
    await _owner_notified(holder, "expired", failure)
    return True


async def _failure_found_written(holder: Holder, since: datetime | None) -> bool:
    """Whether a run of the step taken at ``since`` already wrote its shutdown's failure, its notification before it."""
    if since is None:
        return False
    written = await newest_event(holder.held.session_id, "kind.shutdown_failed")
    return written is not None and written.at >= since


async def _shutdown_at_end(holder: Holder, end: str, *, taken_at: datetime | None = None) -> None:
    """``kind.shutdown`` at a lifetime's end that proceeds, its failure written in the one order, once per step.

    A re-run of the step taken at ``taken_at`` finds the failure written.
    """
    if not await running_handle(holder.held):
        return
    failure = await shutdown_engine(holder.held, holder.runtime)
    if failure is not None and not await _failure_found_written(holder, taken_at):
        await _owner_notified(holder, end, failure)


async def _drop_queued_inputs(holder: Holder, write: SessionWrite, cause: str) -> None:
    for queued in await pending_commands(holder.held.session_id):
        if queued.kind == "input" and queued.taken_at is None:
            await dropping(holder, queued, cause)(write)


async def _stop_running_turn(holder: Holder, cause: WithdrawCause) -> None:
    """Stop the running turn as ``stop`` does, for ``cause``, unless a ``stop`` already did or it settled; await it."""
    turn = holder.held.turn
    if turn is None:
        return
    if not turn.stopped and not (turn.task is not None and turn.task.done()):
        await stop_turn(holder, turn, cause)
    await turn.until_ended()


async def execute_expire(holder: Holder, command: Command) -> None:
    """End the session at its deadline: the turn stopped, queued inputs dropped, work lost, the compute slept."""
    held = holder.held
    record = await held.reread()
    if record.state in ENDED_STATES:
        async with held.fenced() as write:
            await write.take(command.id, held.token)
            await write.done(command.id)
        return
    await _stop_running_turn(holder, "expired")
    try:
        await _shutdown_at_end(holder, "expired")
        if await running_handle(held):
            await sleep_compute(held)
    except Exception as exc:
        await leave_unapplied(held, command, "expire_failed", error_text(exc))
        return
    async with held.fenced() as write:
        record = await held.reread(write)
        await write.take(command.id, held.token)
        await _drop_queued_inputs(holder, write, "expired")
        await close_open_work(held, write, "expired")
        removal_at = _removal_at_end(held, await write.now(), record.expires_at)
        await write.append(
            held.session_id,
            0,
            "session.expired",
            {"expires_at": record.expires_at.isoformat(), "cause": record.expiry_cause},
        )
        await write.set(held.session_id, state="expired", removal_at=removal_at)
        await write.done(command.id)
    await held.reread()


async def execute_close(holder: Holder, command: Command) -> None:
    """Close the session, refused without ``force`` while work is open: the engine down, the kind's remove, disks."""
    held = holder.held
    record = await held.reread()
    force = bool(command.payload.get("force"))
    if record.state == "closed":
        async with held.fenced() as write:
            await write.take(command.id, held.token)
            await write.done(command.id)
        return
    refusal = None if force else open_work_refusal(record, closing=True)
    if refusal is not None:
        await leave_unapplied(held, command, CLOSE_REFUSED, refusal)
        return
    async with held.fenced() as write:
        await write.take(command.id, held.token)
        await write.set(held.session_id, state="closing")
    await held.reread()
    if force:
        await _stop_running_turn(holder, "closed")
    try:
        async with held.fenced() as write:
            await close_open_work(held, write, "closed")
        await _shutdown_at_end(holder, "closed", taken_at=command.taken_at)
        if held.kind.remove is not None:
            await held.kind.remove(held.record)
        await end_compute(held, remove_disks=True)
    except Exception as exc:
        await write_error(held, 0, "close_failed", error_text(exc))
        return
    async with held.fenced() as write:
        record = await held.reread(write)
        now = await write.now()
        await _drop_queued_inputs(holder, write, "closed")
        removal_at = _removal_at_end(held, now, now)
        await write.append(held.session_id, 0, "session.closed", {"by": record.owner, "forced": force})
        await write.set(held.session_id, state="closed", closed_at=now, removal_at=removal_at)
        await write.done(command.id)
    await held.reread()


async def execute_sleep(holder: Holder, command: Command) -> None:
    """Sleep the compute where the one idle definition holds at this moment; else not executed."""
    held = holder.held
    async with held.fenced() as write:
        record = await held.reread(write)
        idle = await is_idle(write, record, await write.now())
        await write.take(command.id, held.token)
        if not idle:
            await write.done(command.id)
    if not idle:
        return
    if not await running_handle(held):
        async with held.fenced() as write:
            await write.done(command.id)
        return
    try:
        if not await shutdown_engine_between_turns(holder, command_done(command, held.token)):
            return
        await sleep_compute(held)
    except Exception as exc:
        await leave_unapplied(held, command, "sleep_failed", error_text(exc))
        return
    async with held.fenced() as write:
        await write.append(held.session_id, 0, "session.asleep", {})
        await write.done(command.id)
    await held.reread()


async def delete_held_session_streams(held: HeldSession) -> None:
    """Delete both streams of the held session; refused once its hold has ended.

    Run before the write that ends the holder's lease — a closed session's release, the remove — so a failure before
    that write leaves the record, and the next holder deletes them again.
    """
    held.require_hold()
    await delete_session_streams(held.session_id)


async def _delete_record(write: SessionWrite, session_id: str) -> bool:
    """Delete the session's record, its log and queue with it: the write that ends the lease, always.

    The fence's renewal ahead of it in the same transaction holds the row.
    """
    await write.execute("DELETE FROM sessions WHERE id = %s", (session_id,))
    return True


async def execute_remove(holder: Holder, command: Command) -> None:
    """Remove the session past its ``removal_at``: the kind's remove, the disks, its inputs' media, streams, record.

    An expired one is removed once it is idle, or at once with ``force``. The record's delete, its last
    act, ends the hold with the lease.
    """
    held = holder.held
    async with held.fenced() as write:
        record = await held.reread(write)
        now = await write.now()
        due = record.removal_at is not None and record.removal_at <= now
        holds = record.state == "closed" or (
            record.state == "expired" and (bool(command.payload.get("force")) or await is_idle(write, record, now))
        )
        await write.take(command.id, held.token)
        if not (due and holds):
            await write.done(command.id)
    if not (due and holds):
        return
    try:
        if record.state == "expired" and held.kind.remove is not None:
            await held.kind.remove(record)
        if record.state == "expired":
            await end_compute(held, remove_disks=True)
    except Exception as exc:
        await leave_unapplied(held, command, "remove_failed", error_text(exc))
        return
    for input_id, media_ids in await inputs_with_attachments(held.session_id):
        await release_input_media(input_id, media_ids)
    await delete_held_session_streams(held)
    await holder.run_lease_ending_write(lambda write: _delete_record(write, held.session_id))


__all__ = [
    "delete_held_session_streams",
    "execute_close",
    "execute_expire",
    "execute_remove",
    "execute_sleep",
    "shutdown_engine_between_turns",
]
