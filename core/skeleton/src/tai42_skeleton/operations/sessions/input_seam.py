"""The input seam: the one write every door's input goes through, at enqueue.

It reads the door context the request entered under — none is an internal error of the bypass
class, a door the registry does not hold is refused in the door's own form — and nothing else of
the door; refuses an empty input, an ended session and an image a kind cannot read; writes the
input record, with the input its turn is handed and the binding it runs under where the door shaped it at the
fire, and its command; and tries the hold. Its answer is ``{input_id, turn}``, ``turn`` the
number of the turn the route's worker started at once, else ``None``: the input is queued. Once the
write commits the session holds the input and its next holder runs it: a failure after the write is
logged with its traceback and the input is answered as queued.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any, ClassVar, Final

from tai42_contract.doors import MissingDoorContextError, UndeclaredDoorError
from tai42_contract.errors import OperationError
from tai42_contract.sessions import SessionInput
from tai42_kit.db import component_store_configured
from tai42_kit.doors import lookup_door

from tai42_skeleton.access_control.user import acting_key
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions.session_views import caller, reached_session
from tai42_skeleton.sessions.actor.started_turns import expect_started, forget_started
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.ended import ended_detail
from tai42_skeleton.sessions.input_admission import refuse_empty_input
from tai42_skeleton.sessions.input_binding import InputBinding
from tai42_skeleton.sessions.input_media import claimed_input_media
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.inputs import find_input, insert_input
from tai42_skeleton.sessions.writes import session_write
from tai42_skeleton.states.context import current_state_context

logger = logging.getLogger(__name__)

_WAITING_SQL: Final = "SELECT 1 FROM session_commands WHERE id = %s AND taken_at IS NULL AND done_at IS NULL"


class InputDoorNotHeldError(OperationError):
    """An input entered through a door the registry does not hold: a code path that bypassed its door."""

    status: ClassVar[int] = 500

    def __init__(self, door: str) -> None:
        """Name the door the registry does not hold."""
        super().__init__(f"input through door {door}, which the registry does not hold")
        self.door = door


def ended_refusal(detail: str) -> ConflictError:
    """The ended session's refusal: its text with its status."""
    return ConflictError(detail)


def _input_door(session_id: str) -> str:
    context = current_state_context()
    if context is None:
        raise MissingDoorContextError(f"an input to session {session_id}")
    try:
        lookup_door(context.door)
    except UndeclaredDoorError as exc:
        raise InputDoorNotHeldError(context.door) from exc
    return context.door


async def _write_input(
    session_id: str,
    input_id: str,
    body: SessionInput,
    door: str,
    reply_to: dict[str, Any] | None,
    *,
    shaped: ShapedInput | None,
    binding: InputBinding | None,
) -> tuple[int, dict[str, Any], asyncio.Future[int | None]]:
    """The input's record, its echo and its command, in one write; and the answer its command's turn gives."""
    command_id: int | None = None
    try:
        async with session_write() as write:
            row = await insert_input(
                write,
                input_id=input_id,
                session_id=session_id,
                text=body.text,
                attachments=list(body.attachments),
                door=door,
                key=acting_key(),
                reply_to=reply_to,
                shaped=shaped,
                binding=binding,
            )
            echo = row.echo()
            await write.append(session_id, 0, "input.received", echo)
            command_id = await write.write_command(session_id, "input", {"input_id": input_id})
            # Expected before the commit makes the command visible: whichever holder of this worker runs it answers.
            started = expect_started(session_id, command_id)
    except BaseException:
        if command_id is not None:
            forget_started(command_id)
        raise
    return command_id, echo, started


async def _turn_started_here(session_id: str, command_id: int, started: asyncio.Future[int | None]) -> int | None:
    """The turn a holder of this worker started for the command, else ``None``: the input is queued."""
    try:
        holder = await hold_and_serve(session_id)
        if holder is not None:
            await holder.until_answered(command_id, started)
        return started.result() if started.done() else None
    finally:
        forget_started(command_id)


async def _log_queued(session_id: str, command_id: int, echo: dict[str, Any]) -> None:
    """Log ``input.queued`` where the input's command still waits untaken.

    The record's row is locked first in the mode a holder's fenced write renews it in, so the take of a holder of any
    worker is either seen here or ordered after this event, while another sender's insert under the row goes through.
    """
    async with session_write() as write:
        await write.lock_record(session_id)
        cursor = await write.execute(_WAITING_SQL, (command_id,))
        if await cursor.fetchone() is not None:
            await write.append(session_id, 0, "input.queued", echo)


async def deliver_input(
    session_id: str,
    body: SessionInput,
    *,
    reply_to: dict[str, Any] | None = None,
    input_id: str | None = None,
    shaped: ShapedInput | None = None,
    binding: InputBinding | None = None,
) -> dict[str, Any]:
    """Write ``body`` as an input of ``session_id`` through the request's door; ``{input_id, turn}``.

    ``input_id`` is the input's id where the caller names it, else a new one. ``shaped`` and ``binding`` are the input
    the turn is handed and the binding it runs under, for an input its door shaped before the write.
    """
    door = _input_door(session_id)
    refuse_empty_input(body)
    record = await reached_session(session_id, delivering=True)
    detail = ended_detail(record, datetime.now(UTC))
    if detail is not None:
        raise ended_refusal(detail)
    input_id = input_id or str(uuid.uuid4())
    claims = (
        claimed_input_media(record, input_id, body.attachments, principal=caller())
        if body.attachments
        else nullcontext()
    )
    async with claims:
        command_id, echo, started = await _write_input(
            session_id, input_id, body, door, reply_to, shaped=shaped, binding=binding
        )
    try:
        turn = await _turn_started_here(session_id, command_id, started)
        if turn is None:
            await _log_queued(session_id, command_id, echo)
    except Exception:
        logger.exception("sessions: session %s holds input %s; a step after its write failed", session_id, input_id)
        turn = None
    return {"input_id": input_id, "turn": turn}


async def input_session(input_id: str) -> str | None:
    """The session holding input ``input_id``, ``None`` where no write of it committed, as with no sessions store."""
    if not component_store_configured(SKELETON_COMPONENT):
        return None
    row = await find_input(input_id)
    return None if row is None else row.session_id


__all__ = ["InputDoorNotHeldError", "deliver_input", "ended_refusal", "input_session"]
