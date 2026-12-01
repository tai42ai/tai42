"""The end of a session and of its compute: the close, the expire, the sleep and the retention's remove.

A shutdown's failure on a session that has ended is the owner's notification and then
``kind.shutdown_failed``, both written before the step that takes the compute down; on a session
that has not ended (a sleep) it fails the session. A provider's, a kind's or the sink's error on one
of these commands is the ``error`` event alone, the session left as it was for the next walk.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from tai42_contract.sessions import SESSION_KIND

from tai42_skeleton.channels.notifications_sink import NotificationSubject, record_notification
from tai42_skeleton.operations.sessions.media_binding import release_input_media
from tai42_skeleton.sessions.actor.compute import end_compute, running_handle, sleep_compute
from tai42_skeleton.sessions.actor.engine import shutdown_engine
from tai42_skeleton.sessions.actor.failure import close_open_work, command_done, fail_session
from tai42_skeleton.sessions.actor.turns import execute_stop
from tai42_skeleton.sessions.ended import ENDED_STATES, state_read
from tai42_skeleton.sessions.idle import is_idle
from tai42_skeleton.sessions.inputs import inputs_with_attachments, read_input
from tai42_skeleton.sessions.log import newest_event
from tai42_skeleton.sessions.queue import Command, pending_commands
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

#: The namespace of a session end's notification id: one record per session, end and addressee.
_NOTIFICATION_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "tai42:sessions")


def _now() -> datetime:
    return datetime.now(UTC)


async def _owner_notified(holder: Holder, end: str, cause: str) -> None:
    record = holder.held.record
    removal = record.removal_at or (_now() + timedelta(seconds=sessions_settings().retention_seconds))
    if end == "closed":
        text = f"Your session {record.id} ({record.agent}) was closed; its engine's shutdown failed: {cause}."
    else:
        text = (
            f"Your session {record.id} ({record.agent}) has ended; its engine's shutdown failed: {cause}. "
            f"Its disks are kept as they are until {removal.isoformat()}, or until you close it."
        )
    notification_id = str(uuid.uuid5(_NOTIFICATION_NAMESPACE, f"{record.id}:{end}:{record.owner}"))
    subject = NotificationSubject.record(SESSION_KIND.key, record.id, owner=record.owner)
    await record_notification(text, subject=subject, notification_id=notification_id)
    async with holder.held.fenced() as write:
        await write.append(holder.held.session_id, 0, "kind.shutdown_failed", {"cause": cause})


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


async def _command_error(holder: Holder, command: Command, code: str, message: str) -> None:
    async with holder.held.fenced() as write:
        await write.append(holder.held.session_id, 0, "error", {"code": code, "message": message})
        await write.done(command.id)


async def _drop_queued_inputs(holder: Holder, write: SessionWrite, cause: str) -> None:
    for queued in await pending_commands(holder.held.session_id):
        if queued.kind == "input" and queued.taken_at is None:
            row = await read_input(queued.payload["input_id"])
            await write.take(queued.id, holder.held.token)
            data = {
                "input_id": row.input_id,
                "text": row.text,
                "attachments": row.attachments,
                "door": row.door,
                "cause": cause,
            }
            await write.append(holder.held.session_id, 0, "input.dropped", data)
            await write.done(queued.id)


async def _stop_running_turn(holder: Holder) -> None:
    turn = holder.held.turn
    if turn is None or turn.task is None or turn.task.done():
        return
    await execute_stop(holder, _stop_command(holder, turn.number))
    await turn.task


def _stop_command(holder: Holder, turn: int) -> Command:
    return Command(0, holder.held.session_id, "stop", {"turn": turn}, _now(), None, None)


async def expire(holder: Holder, command: Command | None) -> None:
    """End the session at its deadline: the turn stopped, queued inputs dropped, work lost, the compute slept."""
    held = holder.held
    record = await held.reread()
    if record.state in ENDED_STATES:
        if command is not None:
            async with held.fenced() as write:
                await write.take(command.id, held.token)
                await write.done(command.id)
        return
    await _stop_running_turn(holder)
    try:
        await _shutdown_at_end(holder, "expired")
        if await running_handle(held):
            await sleep_compute(held)
    except Exception as exc:
        if command is not None:
            await _command_error(holder, command, "expire_failed", str(exc) or type(exc).__name__)
        return
    async with held.fenced() as write:
        record = await held.reread(write)
        if command is not None:
            await write.take(command.id, held.token)
        await _drop_queued_inputs(holder, write, "expired")
        await close_open_work(held, write, "expired")
        removal_at = record.expires_at + timedelta(seconds=sessions_settings().retention_seconds)
        await write.append(
            held.session_id,
            0,
            "session.expired",
            {"expires_at": record.expires_at.isoformat(), "cause": record.expiry_cause},
        )
        await write.set(held.session_id, state="expired", removal_at=removal_at)
        if command is not None:
            await write.done(command.id)
    await held.reread()


async def execute_expire(holder: Holder, command: Command) -> None:
    """The ``expire`` command, whoever wrote it."""
    await expire(holder, command)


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
    if record.open_work and not force:
        await _command_error(
            holder,
            command,
            "close_refused",
            f"the session has {len(record.open_work)} open work items; close with force to end them",
        )
        return
    async with held.fenced() as write:
        await write.take(command.id, held.token)
        await write.set(held.session_id, state="closing")
    await held.reread()
    if force:
        await _stop_running_turn(holder)
    try:
        async with held.fenced() as write:
            await close_open_work(held, write, "closed")
        await _shutdown_at_end(holder, "closed", taken_at=command.taken_at)
        if held.kind.remove is not None:
            await held.kind.remove(held.record)
        await end_compute(held, remove_disks=True)
    except Exception as exc:
        async with held.fenced() as write:
            await write.append(
                held.session_id, 0, "error", {"code": "close_failed", "message": str(exc) or type(exc).__name__}
            )
        return
    async with held.fenced() as write:
        now = await write.now()
        await _drop_queued_inputs(holder, write, "closed")
        removal_at = now + timedelta(seconds=sessions_settings().retention_seconds)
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
        failure = await shutdown_engine(held, holder.runtime)
        if failure is not None:
            if state_read(held.record, _now()) != "expired":
                await fail_session(held, "shutdown_failed", failure, command_done(command, held.token))
                return
            await _owner_notified(holder, "expired", failure)
        await sleep_compute(held)
    except Exception as exc:
        await _command_error(holder, command, "sleep_failed", str(exc) or type(exc).__name__)
        return
    async with held.fenced() as write:
        await write.append(held.session_id, 0, "session.asleep", {})
        await write.done(command.id)
    await held.reread()


async def execute_remove(holder: Holder, command: Command) -> None:
    """Remove the session past its ``removal_at``: the kind's remove, the kept disks, its inputs' media, the record."""
    held = holder.held
    async with held.fenced() as write:
        record = await held.reread(write)
        now = await write.now()
        due = record.removal_at is not None and record.removal_at <= now
        holds = record.state == "closed" or (record.state == "expired" and await is_idle(write, record, now))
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
        await _command_error(holder, command, "remove_failed", str(exc) or type(exc).__name__)
        return
    for input_id, media_ids in await inputs_with_attachments(held.session_id):
        await release_input_media(input_id, media_ids)
    async with held.fenced() as write:
        await write.execute("DELETE FROM sessions WHERE id = %s", (held.session_id,))


__all__ = ["execute_close", "execute_expire", "execute_remove", "execute_sleep", "expire"]
