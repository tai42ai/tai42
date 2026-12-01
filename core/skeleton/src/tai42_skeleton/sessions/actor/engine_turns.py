"""The engine-originated turn: the kind's ``open_turn``, its ``engine_turn`` command, the turn its runtime runs.

A call whose ``frame_id`` the log holds on a ``turn.started`` is answered from the log — the turn's
runtime while it runs, ``turn <n> ended`` once it ended — and writes nothing. Any other call is
refused while a turn runs, through a hold that has ended, or where the session's identity cannot be
bound; else the holder writes the
frame's one command and the call returns when it is executed. The command runs only under the
engine the event came from: none brought up or down, no compute woken since its write, the session
neither ended nor failed, its compute still ``running`` at the ledger; the turn's credentials are
resolved and placed as before every turn, and the turn is bound as the session's own identity under
the ``engine`` door. A command whose frame the log holds on a ``turn.started`` at its execution — the
event presented again while its first call waited — is done with nothing written, its call raising
``turn <n> ended``; every other refusal leaves the command unapplied with its ``error`` at turn ``0``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastmcp.exceptions import ToolError
from tai42_contract.agent_kinds import EngineOrigin, KindEvent, kind_event_refusal

from tai42_skeleton.operations.sessions.doors import ENGINE_DOOR
from tai42_skeleton.sessions.actor.compute import compute_state
from tai42_skeleton.sessions.actor.failure import Ending, failed_code
from tai42_skeleton.sessions.actor.held import RunningTurn, TurnBind
from tai42_skeleton.sessions.actor.turn_binds import session_identity
from tai42_skeleton.sessions.actor.turns import (
    credentials_for_turn,
    end_turn,
    next_turn_number,
    open_turn_row,
    turn_run_id,
    write_kind_event,
)
from tai42_skeleton.sessions.ended import ended_detail, has_ended
from tai42_skeleton.sessions.log import newest_event
from tai42_skeleton.sessions.queue import Command, pending_commands
from tai42_skeleton.sessions.tool_reach import compute_tool_reach, keep_tool_reach
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

#: The cause of a refusal whose engine is not the one the event came from.
_ENGINE_GONE = "engine ended before the turn opened"


@dataclass
class EngineTurnCall:
    """A kind's ``open_turn`` call waiting on its command: the engine it came from, and its answer."""

    engine_epoch: int
    answer: asyncio.Future[int]


def _now() -> datetime:
    return datetime.now(UTC)


async def _logged_turn(holder: Holder, frame_id: str) -> tuple[int, bool] | None:
    """The turn whose ``turn.started`` carries ``frame_id``, and whether the log has ended it."""
    started = await newest_event(holder.held.session_id, "turn.started", frame_id=frame_id)
    if started is None:
        return None
    ended = await newest_event(holder.held.session_id, "turn.ended")
    later_ended = ended is not None and ended.turn == started.turn and (ended.seq or 0) > (started.seq or 0)
    return started.turn, later_ended


async def open_engine_turn(holder: Holder, origin: EngineOrigin, frame_id: str) -> int:
    """Open a turn for the engine's event at ``frame_id``, or take up the one the log holds for it."""
    held = holder.held
    logged = await _logged_turn(holder, frame_id)
    if logged is not None:
        number, ended = logged
        running = held.turn
        if ended or running is None or running.number != number:
            raise ToolError(f"turn {number} ended")
        return number
    if held.turn is not None:
        raise ToolError("a turn is running")
    if holder.stopped:
        raise ToolError(_ENGINE_GONE)
    if await session_identity(held.record) is None:
        identity_of = held.record.key or held.record.owner
        raise ToolError(f"the engine door's identity cannot be bound: {identity_of} carries no live grants")
    call = EngineTurnCall(engine_epoch=held.engine_epoch, answer=asyncio.get_running_loop().create_future())
    command_id: int | None = None
    try:
        async with held.fenced() as write:
            written = await write.write_command(
                held.session_id, "engine_turn", {"origin": origin.model_dump(mode="json"), "frame_id": frame_id}
            )
            # Registered before the commit makes the command visible: whoever executes it finds its call. A hold that
            # ended before the registration refuses no call of it, so the write is rolled back here.
            holder.engine_turn_calls[written] = call
            command_id = written
            if holder.stopped:
                raise ToolError(_ENGINE_GONE)
        holder.poke()
        return await call.answer
    finally:
        if command_id is not None:
            holder.engine_turn_calls.pop(command_id, None)


def refuse_waiting_calls(holder: Holder) -> None:
    """Refuse every call still waiting on the hold that ended: its engine is gone."""
    for call in holder.engine_turn_calls.values():
        if not call.answer.done():
            call.answer.set_exception(ToolError(_ENGINE_GONE))


async def _refusal(holder: Holder, command: Command, call: EngineTurnCall | None) -> str | None:
    """Why the engine turn is not applied at its execution, or ``None`` where it opens."""
    held = holder.held
    record = await held.reread()
    since = await newest_event(held.session_id, "turn.started")
    if since is not None and since.at > command.written_at:
        return f"turn {since.turn} ran since the event"
    if has_ended(record, _now()):
        return ended_detail(record, _now())
    if record.state == "failed":
        return f"session failed ({await failed_code(held)})"
    gone = call is None or call.engine_epoch != held.engine_epoch or not held.engine_up
    if gone or await compute_state(record.sandbox_session_id) != "running":
        return _ENGINE_GONE
    return None


async def _not_applied(holder: Holder, command: Command, message: str) -> None:
    async with holder.held.fenced() as write:
        await _refused_in(holder, command, message, write)


async def _refused_in(holder: Holder, command: Command, message: str, write: SessionWrite) -> None:
    held = holder.held
    await write.take(command.id, held.token)
    await write.append(held.session_id, 0, "error", {"code": "engine_turn_refused", "message": message})
    await write.done(command.id)


def _refused_by_failure(holder: Holder, command: Command) -> Ending:
    """The ending of a placement that failed the session: the command unapplied, ``session failed (<code>)``."""

    async def ending(write: SessionWrite) -> None:
        failed = next(event for event in reversed(write.logged) if event.event == "session.failed")
        await _refused_in(holder, command, f"session failed ({failed.data['code']})", write)

    return ending


def _answer(call: EngineTurnCall | None, number: int | None, refusal: str | None) -> None:
    if call is None or call.answer.done():
        return
    if refusal is not None:
        call.answer.set_exception(ToolError(refusal))
    elif number is not None:
        call.answer.set_result(number)


async def execute_engine_turn(holder: Holder, command: Command) -> None:
    """Open the engine's turn under the engine it came from, or leave the command unapplied with its refusal."""
    held = holder.held
    call = holder.engine_turn_calls.get(command.id)
    logged = await _logged_turn(holder, str(command.payload["frame_id"]))
    if logged is not None:
        async with held.fenced() as write:
            await write.take(command.id, held.token)
            await write.done(command.id)
        _answer(call, None, f"turn {logged[0]} ended")
        return
    refusal = await _refusal(holder, command, call)
    if refusal is not None:
        await _not_applied(holder, command, refusal)
        _answer(call, None, refusal)
        return
    identity = await session_identity(held.record)
    if identity is None:
        refusal = f"the engine door's identity cannot be bound: {held.record.key or held.record.owner}"
        await _not_applied(holder, command, refusal)
        _answer(call, None, refusal)
        return
    refusal = await credentials_for_turn(holder, command, identity, _refused_by_failure(holder, command))
    if refusal is not None:
        _answer(call, None, refusal)
        return
    try:
        number = await _start_engine_turn(holder, command, identity)
    except _PassedDeadlineError as passed:
        _answer(call, None, passed.message)
        return
    _answer(call, number, None)


class _PassedDeadlineError(Exception):
    """The session ended by the moment the engine turn would start: the command was left unapplied."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def _start_engine_turn(holder: Holder, command: Command, identity: object) -> int:
    """Take the command in the write of its ``turn.started``; past the deadline by then, leave it unapplied."""
    held = holder.held
    reach = await compute_tool_reach(held.template.tools, identity)
    async with held.fenced() as write:
        record = await held.reread(write)
        ended = ended_detail(record, await write.now())
        if ended is None:
            number = await next_turn_number(write, held.session_id)
            turn = RunningTurn(
                number=number,
                command_id=command.id,
                input_id=None,
                door=ENGINE_DOOR.name,
                principal=getattr(identity, "principal", None) or held.record.owner,
                key=held.record.key,
                run_id=turn_run_id(held.session_id, number),
                started_at=_now(),
            )
            await open_turn_row(write, held.session_id, turn)
            await write.take(command.id, held.token)
            await write.append(
                held.session_id,
                number,
                "turn.started",
                {"origin": command.payload["origin"]},
                str(command.payload["frame_id"]),
            )
            await write.set(held.session_id, state="running", last_turn_at=await write.now())
            await keep_tool_reach(write, held.session_id, reach)
        else:
            await _refused_in(holder, command, ended, write)
    if ended is not None:
        raise _PassedDeadlineError(ended)
    await held.reread()
    held.turn_binds[number] = TurnBind(door=ENGINE_DOOR.name, identity=identity, reach=reach)
    held.turn = turn
    return number


async def resume_engine_turn(holder: Holder, number: int, frame_id: str) -> None:
    """Hold the engine turn a lost holder left open, before the kind reattaches: its take-up call reads it."""
    held = holder.held
    identity = await session_identity(held.record)
    taken = [command for command in await _engine_commands(holder) if command.payload.get("frame_id") == frame_id]
    if not taken:
        raise LookupError(f"session {held.session_id}: no engine_turn command opened turn {number}")
    turn = RunningTurn(
        number=number,
        command_id=taken[0].id,
        input_id=None,
        door=ENGINE_DOOR.name,
        principal=getattr(identity, "principal", None) or held.record.owner,
        key=held.record.key,
        run_id=turn_run_id(held.session_id, number),
        started_at=_now(),
    )
    held.turn = turn


async def _engine_commands(holder: Holder) -> list[Command]:
    return [command for command in await pending_commands(holder.held.session_id) if command.kind == "engine_turn"]


async def emit_for_engine_turn(holder: Holder, turn: int, event: KindEvent) -> None:
    """Write one checked event of the engine turn ``turn``, its ``usage`` the turn's; after its end, ``turn_ended``."""
    held = holder.held
    running = held.turn
    if running is None or running.number != turn or running.input_id is not None:
        async with held.fenced() as write:
            await write.append(held.session_id, 0, "error", {"code": "turn_ended", "message": f"turn {turn} ended"})
        return
    refusal = kind_event_refusal(held.kind.name, event)
    if refusal is not None:
        async with held.fenced() as write:
            await write.append(held.session_id, turn, "error", {"code": "event_refused", "message": refusal})
        return
    usage = await write_kind_event(holder, turn, event, work_id=None)
    if usage is not None:
        running.usage = usage


async def end_engine_turn(holder: Holder, turn: int) -> None:
    """End the engine turn's events: the holder writes its one ``turn.ended``; a turn already ended takes nothing."""
    running = holder.held.turn
    if running is None or running.number != turn or running.input_id is not None:
        return
    await end_turn(holder, running, usage=running.usage, failed=False)


__all__ = [
    "EngineTurnCall",
    "emit_for_engine_turn",
    "end_engine_turn",
    "execute_engine_turn",
    "open_engine_turn",
    "refuse_waiting_calls",
    "resume_engine_turn",
]
