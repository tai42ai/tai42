"""The input seam: the one write every door's input goes through, at enqueue.

It reads the door context the request entered under — none is an internal error of the bypass
class, a door the registry does not hold is refused in the door's own form — and nothing else of
the door; refuses an empty input, an ended session and an image a kind cannot read; writes the
input record and its command; and tries the hold. Its answer is ``{input_id, turn}``, ``turn`` the
number of the turn the route's worker started at once, else ``None``: the input is queued.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any, ClassVar

from tai42_contract.doors import MissingDoorContextError, UndeclaredDoorError
from tai42_contract.errors import OperationError
from tai42_contract.sessions import SessionInput
from tai42_kit.doors import lookup_door

from tai42_skeleton.access_control.user import acting_key
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.sessions.media_binding import bind_input_media, release_input_media
from tai42_skeleton.operations.sessions.session_holds import try_hold
from tai42_skeleton.operations.sessions.session_views import reached_session
from tai42_skeleton.sessions.actor.started_turns import expect_started, forget_started
from tai42_skeleton.sessions.ended import ended_detail
from tai42_skeleton.sessions.inputs import insert_input
from tai42_skeleton.sessions.writes import session_write
from tai42_skeleton.states.context import current_state_context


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
    session_id: str, input_id: str, body: SessionInput, door: str, reply_to: dict[str, Any] | None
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
            )
            echo: dict[str, Any] = {
                "input_id": input_id,
                "text": row.text,
                "attachments": row.attachments,
                "door": door,
            }
            if reply_to is not None:
                echo["reply_to"] = reply_to
            await write.append(session_id, 0, "input.received", echo)
            command_id = await write.write_command(session_id, "input", {"input_id": input_id})
            # Expected before the commit makes the command visible: whichever holder of this worker runs it answers.
            started = expect_started(command_id)
    except BaseException:
        if command_id is not None:
            forget_started(command_id)
        raise
    return command_id, echo, started


async def _turn_started_here(session_id: str, command_id: int, started: asyncio.Future[int | None]) -> int | None:
    """The turn a holder of this worker started for the command, else ``None``: the input is queued."""
    try:
        holder = await try_hold(session_id)
        if holder is not None:
            await holder.until_answered(started)
        return started.result() if started.done() else None
    finally:
        forget_started(command_id)


async def deliver_input(
    session_id: str, body: SessionInput, *, reply_to: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Write ``body`` as an input of ``session_id`` through the request's door; ``{input_id, turn}``."""
    door = _input_door(session_id)
    if body.is_empty:
        raise BadRequestError("empty input")
    record = await reached_session(session_id, delivering=True)
    detail = ended_detail(record, datetime.now(UTC))
    if detail is not None:
        raise ended_refusal(detail)
    input_id = str(uuid.uuid4())
    await bind_input_media(record, input_id, body.attachments, route_delivered=reply_to is not None)
    try:
        command_id, echo, started = await _write_input(session_id, input_id, body, door, reply_to)
    except BaseException:
        await release_input_media(input_id, body.attachments)
        raise
    turn = await _turn_started_here(session_id, command_id, started)
    if turn is None:
        async with session_write() as write:
            await write.append(session_id, 0, "input.queued", echo)
    return {"input_id": input_id, "turn": turn}


__all__ = ["InputDoorNotHeldError", "deliver_input", "ended_refusal"]
