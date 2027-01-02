"""The session's errors and its failure, each written in the holder's one fenced write, and the kind-call door.

An ``error {code, message}`` stands under one turn, ``0`` the session's own, and fails that turn where it is marked
``fails_turn``; one ``session.failed`` marks one failure.

The failure's write ends, beside it, what the failing step served (``ending``): an input's drop, an
open's command done, a rewind's or an engine turn's command unapplied; and closes the open work as lost.
It posts its compute's end on the held session, and the holder's drain ends that compute once, its disks kept,
so the failure is on the record before the compute goes down and a stopped holder touches no compute. A session a
fork is opening fails with its source's ``error`` under the same code and message: a fork's two logs carry
one code.

The kind's failure outside a turn is a ``fail`` command on the session's queue, executed by the holder in one fenced
write that takes and marks it done: its ``session.failed`` with the step's ending, or nothing on a session that has
ended. A step reads a kind call outside a turn through the kind-call door, whose exit reads the call's whole outcome: a
``fail`` pending at the exit, whoever of the kind's wrote it, is executed there and, on a session that has not ended,
writes its failure with the step's ending and ends the step whatever the kind does after; a raise with no failure
written there is read as the caller says, the kind's failure read so writing nothing on a session that has ended; a
return with none pending goes on, unless the kind reported its engine's end in the step needing the engine, ended there.
The exit reads the worker's stop first: a stop told by then ends the hold there, writing nothing more.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

from tai42_kit.utils.error_text import error_text, failure_text

from tai42_skeleton.sessions.actor.ask_ends import withdraw_work_asks
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.ended import has_ended
from tai42_skeleton.sessions.log import newest_event
from tai42_skeleton.sessions.queue import Command, pending_fail
from tai42_skeleton.sessions.writes import SessionWrite

logger = logging.getLogger(__name__)

#: What the failing step served, ended in the failure's write.
Ending = Callable[[SessionWrite], Awaitable[None]]

#: How a kind call's raise is read where no failure of the kind's is pending at the call's exit; ``True`` where the
#: step ends on it.
RaiseReading = Callable[[Exception], Awaitable[bool]]


#: The events whose data is a failure's ``{code, message}``.
FailureEvent = Literal["error", "session.failed"]


@dataclass
class KindCall:
    """One kind call outside a turn: ``ended`` where the step ends at it.

    The step ends there where the kind's pending ``fail`` wrote the session's failure at the call's exit, or its raise
    was read as the session's failure or the kind's refusal.
    """

    ended: bool = False


def command_done(command: Command, token: str) -> Ending:
    """The ending that takes the command, where it is not yet, and marks it done."""

    async def ending(write: SessionWrite) -> None:
        await write.take(command.id, token)
        await write.done(command.id)

    return ending


def command_unapplied(command: Command, token: str, code: str, message: str, *, done: bool = True) -> Ending:
    """The ending of a command left unapplied: taken where it is not yet, its ``error`` at turn ``0``, done.

    With ``done`` false it stays taken and not done: what it owes an address is sent before it is.
    """

    async def ending(write: SessionWrite) -> None:
        await write.take(command.id, token)
        await append_failure(write, command.session_id, 0, "error", code, message)
        if done:
            await write.done(command.id)

    return ending


async def append_failure(
    write: SessionWrite,
    session_id: str,
    turn: int,
    event: FailureEvent,
    code: str,
    message: str,
    *,
    work_id: str | None = None,
    fails_turn: bool = False,
) -> str:
    """Log a failure's ``event {code, message}`` in ``write``: the one door the platform writes such an event by.

    ``fails_turn`` marks the ``error`` the turn fails by, as a kind marks its own. The text the event holds is returned.
    """
    stored = failure_text(message)
    data: dict[str, Any] = {"code": code, "message": stored}
    if fails_turn:
        data["fails_turn"] = True
    await write.append(session_id, turn, event, data, work_id=work_id)
    return stored


async def leave_unapplied(held: HeldSession, command: Command, code: str, message: str) -> None:
    """Leave ``command`` unapplied with its ``error {code, message}`` in one fenced write."""
    async with held.fenced() as write:
        await command_unapplied(command, held.token, code, message)(write)


async def write_error(held: HeldSession, number: int, code: str, message: str, *, work_id: str | None = None) -> str:
    """Write one fenced ``error {code, message}`` under turn ``number``, of the open work ``work_id`` where given.

    The text the event holds is returned.
    """
    async with held.fenced() as write:
        return await append_failure(write, held.session_id, number, "error", code, message, work_id=work_id)


async def nothing_more(write: SessionWrite) -> None:  # noqa: ARG001 - every ending is handed the write it may add to; this one adds nothing
    """The ending of a step that served nothing more: a take-over, a between-turn refresh."""
    return


async def close_open_work(held: HeldSession, write: SessionWrite, cause: str) -> None:
    """Close every open work id as lost under ``cause``, its asks withdrawn.

    Each ``background.lost`` is stamped with its work's turn and id.
    """
    record = await held.reread(write)
    for work_id, turn in record.open_work.items():
        data = {"work_id": work_id, "cause": cause}
        await write.append(held.session_id, turn, "background.lost", data, work_id=work_id)
    if record.open_work:
        await write.set(held.session_id, open_work={}, last_work_at=await write.now())
        await withdraw_work_asks(held, write, record.open_work)


async def _write_failure(held: HeldSession, write: SessionWrite, code: str, message: str, ending: Ending) -> None:
    """Write ``session.failed {code, message}`` and ``ending`` in ``write``; it posts its compute's end.

    The post is the write's last act: a write that does not commit raises, which ends the hold, and an ended hold acts
    on no compute.
    """
    await close_open_work(held, write, "failed")
    await append_failure(write, held.session_id, 0, "session.failed", code, message)
    await write.set(held.session_id, state="failed")
    if held.held_under is not None:
        await append_failure(write, held.held_under, 0, "error", code, message)
    await ending(write)
    await held.reread(write)
    held.compute_to_end = True


async def write_kind_failure(held: HeldSession, write: SessionWrite, code: str, message: str, ending: Ending) -> bool:
    """Write the kind's failure outside a turn in ``write``; ``True`` where it failed the session.

    On a session that has not ended: ``session.failed {code, message}`` with ``ending``, its compute's end posted. On
    one that has ended, read in this write: nothing — an ended session fails no more.
    """
    record = await held.reread(write)
    if has_ended(record, await write.now()):
        return False
    await _write_failure(held, write, code, message, ending)
    return True


async def fail_session(held: HeldSession, code: str, message: str, ending: Ending = nothing_more) -> None:
    """Write ``session.failed {code, message}`` and ``ending`` in one fenced write; it posts its compute's end.

    The record is refreshed in the write; nothing follows the write door's return.
    """
    async with held.fenced() as write:
        await _write_failure(held, write, code, message, ending)


async def execute_fail(held: HeldSession, write: SessionWrite, command: Command, ending: Ending) -> bool:
    """Execute the kind's ``fail`` command in ``write``, taking it and marking it done; ``True`` where it failed it.

    On a session that has ended it writes nothing more; on any other its ``session.failed`` with ``ending``.
    """
    await write.take(command.id, held.token)
    failed = await write_kind_failure(
        held, write, str(command.payload["code"]), str(command.payload["message"]), ending
    )
    await write.done(command.id)
    return failed


async def execute_pending_fail(held: HeldSession, write: SessionWrite, ending: Ending) -> bool:
    """Execute in ``write`` the session's first pending ``fail``, where one is; ``True`` where the session failed."""
    command = await pending_fail(held.session_id, write)
    return command is not None and await execute_fail(held, write, command, ending)


def fails_under(held: HeldSession, code: str, ending: Ending) -> RaiseReading:
    """A kind call's raise read as the kind's failure under ``code``, with ``ending``; nothing on an ended session."""

    async def reading(exc: Exception) -> bool:
        async with held.fenced() as write:
            return await write_kind_failure(held, write, code, error_text(exc), ending)

    return reading


def refuses_as(held: HeldSession, command: Command, code: str) -> RaiseReading:
    """A kind call's raise read as the kind's refusal: ``command`` left unapplied with its ``error`` under ``code``."""

    async def reading(exc: Exception) -> bool:
        await leave_unapplied(held, command, code, error_text(exc))
        return True

    return reading


@asynccontextmanager
async def kind_call(held: HeldSession, ending: Ending, on_raise: RaiseReading) -> AsyncIterator[KindCall]:
    """The kind-call door, refused once the hold has ended; its exit reads the call's whole outcome.

    A worker's stop told by the exit raises ``WorkerStoppedError`` there, a raise of the call logged beside it: the next
    holder redoes the step. A ``fail`` pending at the exit, written during the call or before it, is executed there; on
    a session that has not ended it writes the failure with ``ending`` and ends the step whatever the kind does beside
    it, so a raise beside it is logged; a raise with no failure written there is read through ``on_raise``, whose own
    raise propagates: the step ends where the reading wrote the session's failure or the kind's refusal; on a session
    that has ended the kind's failure is nothing (an ended session fails no more, wanting no engine and starting no
    turn), so the raise is logged here and the step goes on to meet the ended state at its next read, as it does after a
    ``fail`` executed there. A return with none pending goes on, unless the kind reported its engine's end during the
    call or before it in the step: the step needing the engine ends there, as a pending ``fail`` executes there, read
    behind the writes in flight.
    """
    held.require_hold()
    call = KindCall()
    raised: Exception | None = None
    try:
        yield call
    except Exception as exc:
        raised = exc
    if held.hold.stop_told and raised is not None:
        logger.warning("session %s: the kind raised as its worker stops: %r", held.session_id, raised)
    held.read_stop()
    pending = await pending_fail(held.session_id)
    if pending is not None:
        async with held.fenced() as write:
            call.ended = await execute_fail(held, write, pending, ending)
    if call.ended:
        if raised is not None:
            logger.warning("session %s: the kind raised beside its failure: %r", held.session_id, raised)
        return
    if raised is not None:
        call.ended = True
        if not await on_raise(raised):
            call.ended = False
            logger.warning(
                "session %s: the kind raised on a session that has ended; nothing written: %r", held.session_id, raised
            )
    if await _step_ended(held):
        call.ended = True


async def _step_ended(held: HeldSession) -> bool:
    """Whether the step needing the engine has ended, however its command was taken.

    Read behind the writes in flight where the kind reported its engine's end, the report's own among them.
    """
    step = held.engine_step
    if step is None:
        return False
    if not step.taken and held.engine_found_gone:
        await held.after_writes_in_flight()
    return step.taken


async def kind_step(
    held: HeldSession, ending: Ending, member: Coroutine[Any, Any, Any], on_raise: RaiseReading
) -> bool:
    """Run the kind's ``member`` outside a turn through the kind-call door; ``False`` where the step ended there.

    Refused, the member closed unrun, once the hold has ended; the member closed unrun, the step ended, once the step
    needing the engine has ended or the kind reported its engine's end before it in the step, read behind the writes in
    flight. Every exit closes the member where it did not run.
    """
    try:
        if await _step_ended(held):
            return False
        async with kind_call(held, ending, on_raise) as call:
            await member
    finally:
        member.close()
    return not call.ended


def failed_refusal(code: str) -> str:
    """The refusal of an act on a session that failed under ``code``: ``session failed (<code>)``."""
    return f"session failed ({code})"


async def failed_code(held: HeldSession) -> str:
    """The code of the session's newest ``session.failed``: the failure a step that failed just wrote."""
    failed = await newest_event(held.session_id, "session.failed")
    if failed is None:
        raise LookupError(f"session {held.session_id} has no session.failed")
    return str(failed.data["code"])


__all__ = [
    "Ending",
    "KindCall",
    "RaiseReading",
    "append_failure",
    "close_open_work",
    "command_done",
    "command_unapplied",
    "execute_fail",
    "execute_pending_fail",
    "fail_session",
    "failed_code",
    "failed_refusal",
    "fails_under",
    "kind_call",
    "kind_step",
    "leave_unapplied",
    "nothing_more",
    "refuses_as",
    "write_error",
    "write_kind_failure",
]
