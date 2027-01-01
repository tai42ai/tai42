"""The engine-originated turn: the kind's ``open_turn``, its ``engine_turn`` command, the turn its runtime runs.

A call through a hold that has ended is refused first, as the fence refuses every act through it. A call whose
``frame_id`` the log holds on a ``turn.started`` is answered — the turn's runtime while its events run, ``turn <n>
ended`` once they ended, its ``turn.ended`` written or not yet — and writes nothing. Any other call is refused while a
turn the holder holds runs or waits, from its ``turn.started`` to the end of its events, or where the session's identity
cannot be bound; else the holder writes the frame's one command, one after a turn's events ended run behind that turn's
end, and the call returns when it is executed, or raises where the holder's task ends first: the command lost with its
worker. The command runs only under the engine the event came from: none brought up or down, no compute woken since its
write, the session neither ended nor failed, its compute still ``running`` at the ledger, its agent and each tool its
template names not deleted; the turn's credentials are resolved and placed as before every turn, and the turn is bound
as the session's own identity under the ``engine`` door; a kind's ``fail`` pending in the write that would start the
turn is executed there instead, the command left unapplied, and the kind's report of its engine's end during the step
leaves it unapplied in the report's write. A command whose frame the log holds on a ``turn.started`` at its execution —
the event presented again while its first call waited — is done with nothing written, its call raising ``turn <n>
ended``; every other refusal leaves the command unapplied with its ``error`` at turn ``0``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import EngineOrigin, KindEvent
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.sessions.act_refusals import ActRefusedError, LeftToNextHolderError
from tai42_skeleton.sessions.actor.address_replies import origin_address, resend_resumed_finals
from tai42_skeleton.sessions.actor.compute import compute_state
from tai42_skeleton.sessions.actor.engine_gone import ENGINE_ENDED_BEFORE_TURN
from tai42_skeleton.sessions.actor.engine_step import EngineStep, needing_engine
from tai42_skeleton.sessions.actor.failure import (
    Ending,
    command_done,
    command_unapplied,
    execute_pending_fail,
    failed_code,
    failed_refusal,
    write_error,
)
from tai42_skeleton.sessions.actor.held import RunningTurn, TurnBind, turn_principal
from tai42_skeleton.sessions.actor.kind_events import event_refusal, refuse_unrecordable
from tai42_skeleton.sessions.actor.turn_binds import bound_session_identity, refused_where_unbound
from tai42_skeleton.sessions.actor.turn_end import logged_failure
from tai42_skeleton.sessions.actor.turn_names import held_names_for_turn
from tai42_skeleton.sessions.actor.turns import (
    credentials_for_turn,
    end_turn,
    next_turn_number,
    open_turn_row,
    write_kind_event,
    write_turn_failure,
)
from tai42_skeleton.sessions.ended import ended_detail, has_ended
from tai42_skeleton.sessions.engine_door import ENGINE_DOOR
from tai42_skeleton.sessions.log import newest_event
from tai42_skeleton.sessions.queue import Command, pending_engine_turns
from tai42_skeleton.sessions.tool_reach import compute_tool_reach, keep_tool_reach
from tai42_skeleton.sessions.turn_rows import turn_run_id, turn_start
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


@dataclass
class EngineTurnCall:
    """A kind's ``open_turn`` call waiting on its command: the engine it came from, and its answer."""

    engine_epoch: int
    answer: asyncio.Future[int]


def _now() -> datetime:
    return datetime.now(UTC)


def _origin_kind_unnamed(command: Command) -> bool:
    """Whether the engine turn ``command`` opens names no origin kind on its ``turn.started``."""
    return command.payload["origin"]["kind"] is None


async def _logged_turn(holder: Holder, frame_id: str) -> tuple[int, bool] | None:
    """The turn whose ``turn.started`` carries ``frame_id``, and whether the log has ended it."""
    started = await newest_event(holder.held.session_id, "turn.started", frame_id=frame_id)
    if started is None:
        return None
    ended = await newest_event(holder.held.session_id, "turn.ended")
    later_ended = ended is not None and ended.turn == started.turn and (ended.seq or 0) > (started.seq or 0)
    return started.turn, later_ended


async def open_engine_turn(holder: Holder, origin: EngineOrigin, frame_id: str) -> int:
    """Open a turn for the engine's event at ``frame_id``, or take up the one the log holds for it.

    Through a hold that has ended it is refused before anything is read, as the fence refuses; so is an origin kind or
    a ``frame_id`` the log cannot hold.
    """
    held = holder.held
    held.require_hold()
    refuse_unrecordable("the turn's origin kind", origin.kind)
    refuse_unrecordable("the turn's frame_id", frame_id)
    logged = await _logged_turn(holder, frame_id)
    if logged is not None:
        number, ended = logged
        if ended or held.running_engine_turn(number) is None:
            raise ActRefusedError(f"turn {number} ended")
        return number
    if held.turn_with_events_running() is not None:
        raise ActRefusedError("a turn is running")
    with refused_where_unbound():
        await bound_session_identity(held.record)
    call = EngineTurnCall(engine_epoch=held.engine_epoch, answer=asyncio.get_running_loop().create_future())
    command_id: int | None = None
    try:
        async with held.fenced() as write:
            written = await write.write_command(
                held.session_id, "engine_turn", {"origin": origin.model_dump(mode="json"), "frame_id": frame_id}
            )
            # Registered before the commit makes the command visible: whoever executes it finds its call.
            holder.engine_turn_calls[written] = call
            command_id = written
        holder.poke()
        if not await holder.until_done_or_lost(call.answer):
            raise LeftToNextHolderError(f"engine turn {frame_id} was lost with its worker")
        return call.answer.result()
    finally:
        if command_id is not None:
            holder.engine_turn_calls.pop(command_id, None)


async def _refusal(holder: Holder, command: Command, call: EngineTurnCall | None) -> str | None:
    """Why the engine turn is not applied at its execution, or ``None`` where it opens.

    The engine's fact is read last, after every read that awaits.
    """
    held = holder.held
    record = await held.reread()
    since = await newest_event(held.session_id, "turn.started")
    if since is not None and since.at > command.written_at:
        return f"turn {since.turn} ran since the event"
    if has_ended(record, _now()):
        return ended_detail(record, _now())
    if record.state == "failed":
        return failed_refusal(await failed_code(held))
    if await compute_state(record.sandbox_session_id) != "running":
        return ENGINE_ENDED_BEFORE_TURN
    if call is None or call.engine_epoch != held.engine_epoch or not held.engine_up:
        return ENGINE_ENDED_BEFORE_TURN
    return None


def _refused(holder: Holder, command: Command, message: str) -> Ending:
    return command_unapplied(command, holder.held.token, "engine_turn_refused", message)


def _session_failed(write: SessionWrite) -> str:
    """The refusal of an engine turn whose session ``write`` failed."""
    failed = next(event for event in reversed(write.logged) if event.event == "session.failed")
    return failed_refusal(str(failed.data["code"]))


def _refused_by_failure(holder: Holder, command: Command) -> Ending:
    """The ending of a step that failed the session before the turn: the command unapplied, its failure's text."""

    async def ending(write: SessionWrite) -> None:
        await _refused(holder, command, _session_failed(write))(write)

    return ending


def _answer(call: EngineTurnCall | None, number: int | None, refusal: str | None) -> None:
    if call is None or call.answer.done():
        return
    if refusal is not None:
        call.answer.set_exception(ActRefusedError(refusal))
    elif number is not None:
        call.answer.set_result(number)


async def execute_engine_turn(holder: Holder, command: Command) -> None:
    """Open the engine's turn under the engine it came from, or leave the command unapplied with its refusal.

    The whole execution up to the turn's start is the step needing the engine: the kind's report of its engine's end
    anywhere in it leaves the command unapplied, ``engine ended before the turn opened``.
    """
    call = holder.engine_turn_calls.get(command.id)
    async with needing_engine(holder.held, _refused(holder, command, ENGINE_ENDED_BEFORE_TURN)) as step:
        number, refusal = await _step_to_engine_turn(holder, command, call, step)
    _answer(call, number, ENGINE_ENDED_BEFORE_TURN if step.taken_at_engine_end else refusal)


async def _step_to_engine_turn(
    holder: Holder, command: Command, call: EngineTurnCall | None, step: EngineStep
) -> tuple[int | None, str | None]:
    """The engine turn's step: its turn's number, or the refusal it ended on."""
    held = holder.held
    logged = await _logged_turn(holder, str(command.payload["frame_id"]))
    if logged is not None:
        await step.end(held, command_done(command, held.token))
        return None, f"turn {logged[0]} ended"
    refusal = await _refusal(holder, command, call)
    identity = None
    if refusal is None:
        try:
            identity = await bound_session_identity(held.record)
        except IdentityBindError as unbound:
            refusal = error_text(unbound)
    if refusal is not None:
        await step.end(held, _refused(holder, command, refusal))
        return None, refusal
    refusal = await held_names_for_turn(held, command, step)
    if refusal is not None:
        return None, refusal
    refusal = await credentials_for_turn(
        holder, command, identity, step, step.ending(_refused_by_failure(holder, command))
    )
    if refusal is not None:
        return None, refusal
    try:
        return await _start_engine_turn(holder, command, identity, step), None
    except _NotStartedError as refused:
        return None, refused.message


class _NotStartedError(Exception):
    """The engine turn did not start in the write of its ``turn.started``: the command was left unapplied."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def _start_engine_turn(holder: Holder, command: Command, identity: object, step: EngineStep) -> int:
    """Take the command in the write of its ``turn.started``; ended or failed by then, leave it unapplied.

    A step the kind's report of its engine's end ended has left it unapplied already.
    """
    held = holder.held
    reach = await compute_tool_reach(held.template, identity)
    held.read_stop()
    async with held.fenced() as write:
        taken = await _take_engine_turn(holder, command, identity, step, write)
        if isinstance(taken, RunningTurn):
            await keep_tool_reach(write, held.session_id, reach)
    if isinstance(taken, str):
        raise _NotStartedError(taken)
    await held.reread()
    held.turn_binds[taken.number] = TurnBind(
        door=ENGINE_DOOR.name, identity=identity, reach=reach, retry=held.template.retry
    )
    held.turn = taken
    return taken.number


async def _take_engine_turn(
    holder: Holder, command: Command, identity: object, step: EngineStep, write: SessionWrite
) -> RunningTurn | str:
    """The turn whose start ``write`` holds, or why the session's end or failure left the command unapplied."""
    held = holder.held
    record = await held.reread(write)
    refusal = ended_detail(record, await write.now())
    if step.taken:
        return ENGINE_ENDED_BEFORE_TURN
    if refusal is not None:
        await step.ending(_refused(holder, command, refusal))(write)
        return refusal
    if await execute_pending_fail(held, write, step.ending(_refused_by_failure(holder, command))):
        return _session_failed(write)
    number = await next_turn_number(write, held.session_id)
    turn = RunningTurn(
        number=number,
        command_id=command.id,
        input_id=None,
        door=ENGINE_DOOR.name,
        principal=turn_principal(held.record, identity),
        key=held.record.key,
        run_id=turn_run_id(held.session_id, number),
        started_at=_now(),
        address=origin_address(record),
        origin_kind_unnamed=_origin_kind_unnamed(command),
    )
    step.started(turn)
    await open_turn_row(held, write, turn)
    await write.take(command.id, held.token)
    await write.append(
        held.session_id,
        number,
        "turn.started",
        {"origin": command.payload["origin"]},
        str(command.payload["frame_id"]),
    )
    await write.set(held.session_id, state="running", last_turn_at=await write.now())
    return turn


async def resume_engine_turn(holder: Holder, number: int, frame_id: str) -> None:
    """Hold the engine turn a lost holder left open, before the compute is read: a take-up from ``attach`` reads it."""
    held = holder.held
    taken = [
        command
        for command in await pending_engine_turns(held.session_id)
        if command.payload.get("frame_id") == frame_id
    ]
    if not taken:
        raise LookupError(f"session {held.session_id}: no engine_turn command opened turn {number}")
    start = await turn_start(held.session_id, number)
    turn = RunningTurn(
        number=number,
        command_id=taken[0].id,
        input_id=None,
        door=ENGINE_DOOR.name,
        principal=start.account,
        key=held.record.key,
        run_id=turn_run_id(held.session_id, number),
        started_at=start.started_at,
        address=origin_address(held.record),
        origin_kind_unnamed=_origin_kind_unnamed(taken[0]),
        failed_by=await logged_failure(held.session_id, number),
    )
    await resend_resumed_finals(held, turn)
    held.turn = turn


async def emit_for_engine_turn(holder: Holder, turn: int, event: KindEvent) -> None:
    """Write one checked event of the engine turn ``turn``, its ``usage`` the turn's; after its end, ``turn_ended``.

    An event refused fails the turn, which runs on to its kind's end.
    """
    held = holder.held
    running = held.running_engine_turn(turn)
    if running is None:
        await write_error(holder.held, 0, "turn_ended", f"turn {turn} ended")
        return
    refusal = event_refusal(held.kind.name, event)
    if refusal is not None:
        await write_turn_failure(holder, running, "event_refused", refusal)
        return
    usage = await write_kind_event(holder, turn, event, work_id=None)
    if usage is not None:
        running.usage = usage


async def end_engine_turn(holder: Holder, turn: int, origin_kind: str | None) -> None:
    """End the engine turn's events: the holder writes its one ``turn.ended``; a turn already ended takes nothing.

    ``origin_kind`` is written on the ``turn.ended`` of a turn whose ``turn.started`` named no kind, and read into
    nothing for one whose open named it. One the log cannot hold is refused where it would be written, the turn running
    on.
    """
    running = holder.held.running_engine_turn(turn)
    if running is None:
        return
    if running.origin_kind_unnamed:
        refuse_unrecordable("the turn's origin kind", origin_kind)
        running.ended_origin_kind = origin_kind
    await end_turn(holder, running, usage=running.usage)


__all__ = [
    "EngineTurnCall",
    "emit_for_engine_turn",
    "end_engine_turn",
    "execute_engine_turn",
    "open_engine_turn",
    "resume_engine_turn",
]
