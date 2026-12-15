"""The open — the session's first command — and the take-over a holder makes before it executes anything.

Every step of the open is idempotent over the kept disks and is run again from the record's facts:
a ledger row says the create happened, ``built_version`` that the build did, ``session.opened``
not yet written that the engine's start is run again before it. The take-over ends what a lost
holder held alone — its bridge calls in flight, the kind's asks it logged and never persisted, its
engine turns written and not taken — then reattaches where the compute is up. A turn it ends ``worker lost`` leaves
its command taken: the drain finishes it, with what it owes an address. The kind's report of its engine's end during
``attach`` is read as ``attach``'s answer ``gone``, whatever the member returned.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import Acknowledged, AcknowledgedAsk, AcknowledgedTurn, EngineState
from tai42_contract.monitoring import TokenUsage

from tai42_skeleton.interactions.session_ask import session_ask_held
from tai42_skeleton.sessions.actor.ask_ends import withdraw_call_asks, withdraw_unheld_asks
from tai42_skeleton.sessions.actor.bridge import BridgeCallMade, arguments_digest, end_bridge_call, lost_result
from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError, bring_compute_up, running_handle
from tai42_skeleton.sessions.actor.engine import engine_wanted_between_turns, start_engine
from tai42_skeleton.sessions.actor.engine_gone import write_engine_loss
from tai42_skeleton.sessions.actor.engine_turns import resume_engine_turn
from tai42_skeleton.sessions.actor.failure import command_done, fail_session, nothing_more
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.turn_binds import session_identity
from tai42_skeleton.sessions.actor.turn_end import TurnEnd, reported_usage, write_turn_end
from tai42_skeleton.sessions.actor.turns import bridge_end_writer, resume_turn, turn_run_id
from tai42_skeleton.sessions.actor.workspace_build import build_workspace
from tai42_skeleton.sessions.inputs import input_of_turn
from tai42_skeleton.sessions.log import (
    newest_event,
    newest_frame_id,
    open_turn_started,
    pending_asks,
    unanswered_bridge_calls,
    unhanded_asks,
)
from tai42_skeleton.sessions.queue import Command, pending_commands
from tai42_skeleton.sessions.tool_reach import compute_tool_reach, keep_tool_reach
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

#: The session's ``error`` message of a take-over whose ``attach`` answered ``gone`` of itself with work open.
GONE_AT_TAKE_OVER = "the engine was gone when the session was taken over; its open work is lost"


async def execute_open(holder: Holder, command: Command) -> None:
    """Create and prepare the sandbox session, build, bring the engine up where asked, then ``session.opened``."""
    held = holder.held
    record = await held.reread()
    done = command_done(command, held.token)
    if record.state != "opening":
        async with held.fenced() as write:
            await done(write)
        return
    try:
        if not await running_handle(held):
            await check_build_sources(held, held.template)
            sandbox_session_id = await bring_compute_up(held, failure_code="open_failed")
            async with held.fenced() as write:
                await write.set(held.session_id, sandbox_session_id=sandbox_session_id)
            await held.reread()
        await build_workspace(holder, failure_code="open_failed", previous_version=held.record.built_version)
    except StepFailedError as failure:
        await fail_session(held, failure.code, failure.message, done)
        return
    reach = await open_reach(held)
    if reach is None:
        message = f"session {held.session_id}'s own identity cannot be bound"
        await fail_session(held, "open_failed", message, done)
        return
    if record.keep_running and not await start_engine(held, holder.runtime, done):
        return
    async with held.fenced() as write:
        await write.set(held.session_id, state="idle")
        opened = await held.reread(write)
        await write.append(held.session_id, 0, "session.opened", opened.model_dump(mode="json"))
        await keep_tool_reach(write, held.session_id, reach)
        await done(write)
    await held.reread()


async def open_reach(held: HeldSession) -> list[str] | None:
    """The tool reach an open keeps, under the session's own identity; ``None`` where that identity cannot be bound."""
    identity = await session_identity(held.record)
    return None if identity is None else await compute_tool_reach(held.template.tools, identity)


async def logged_acknowledgement(session_id: str) -> Acknowledged:
    """What the log holds of the engine's frames: the newest ``frame_id``, the turn it holds open, the asks waited on.

    The asks are the kind's own the log has not ended, and those it has ended whose ``answer`` command is taken and not
    done: their end is still to be handed.
    """
    started = await open_turn_started(session_id)
    open_turn = None if started is None else AcknowledgedTurn(turn=started.turn, frame_id=started.frame_id)
    waited = [*await pending_asks(session_id), *await unhanded_asks(session_id)]
    asks = [
        AcknowledgedAsk(ask_id=asked.data["ask_id"], frame_id=asked.frame_id, turn=asked.turn, work_id=asked.work_id)
        for asked in sorted(waited, key=lambda asked: asked.seq or 0)
        if asked.frame_id is not None and asked.data.get("call_id") is None
    ]
    return Acknowledged(frame_id=await newest_frame_id(session_id), turn=open_turn, asks=asks)


async def _answer_lost_calls(holder: Holder) -> None:
    """End every call the log holds no ``bridge.result`` for as lost, under its turn, its asks withdrawn."""
    held = holder.held
    for event in await unanswered_bridge_calls(held.session_id):
        call_id = str(event.data["call_id"])
        made = BridgeCallMade(
            call_id=call_id, name=str(event.data["name"]), arguments_digest=arguments_digest(event.data["arguments"])
        )
        async with held.fenced() as write:
            await withdraw_call_asks(held, write, event.turn, call_id, "worker lost")
        await end_bridge_call(bridge_end_writer(holder, event.turn, event.work_id), made, lost_result(call_id))


async def _withdraw_unheld_asks(holder: Holder) -> None:
    """Withdraw the kind's asks the log holds pending and the machinery does not, before the kind is told of its asks.

    The machinery's reads run outside the fence.
    """
    held = holder.held
    unheld = [
        asked
        for asked in await pending_asks(held.session_id)
        if asked.data.get("call_id") is None and not await session_ask_held(str(asked.data["ask_id"]))
    ]
    if unheld:
        async with held.fenced() as write:
            await withdraw_unheld_asks(held, write, unheld)


async def _refuse_lost_engine_turns(holder: Holder, write: SessionWrite) -> None:
    for command in await pending_commands(holder.held.session_id):
        if command.kind == "engine_turn" and command.taken_at is None:
            frame_id = command.payload.get("frame_id")
            await write.append(
                holder.held.session_id,
                0,
                "error",
                {"code": "engine_turn_refused", "message": f"engine turn {frame_id} was lost with its worker"},
            )
            await write.done(command.id)


async def take_over(holder: Holder) -> None:
    """End what a lost holder held alone, then reattach where the compute is up and end a turn no engine runs.

    An engine ``attach`` found gone whose end the take-over wrote is the drain's to decide by the one rule; one that
    keeps an engine up brings it up again here.
    """
    held = holder.held
    record = await held.reread()
    if record.state in {"opening", "closed"}:
        return
    await _answer_lost_calls(holder)
    await _withdraw_unheld_asks(holder)
    async with held.fenced() as write:
        await _refuse_lost_engine_turns(holder, write)
    acknowledged = await logged_acknowledgement(held.session_id)
    open_turn = acknowledged.turn if record.state in {"running", "waiting"} else None
    engine_state, reported = await _reattach(holder, acknowledged, open_turn)
    await held.reread()
    turn_ended = open_turn is not None and await _finish_open_turn(holder, open_turn, engine_state)
    if engine_state == "gone":
        loss_written = await _write_engine_found_gone(held, reported)
        held.engine_found_gone = turn_ended or loss_written
    await held.reread()
    if (
        engine_state == "gone"
        and held.sandbox is not None
        and held.record.state == "idle"
        and engine_wanted_between_turns(held)
    ):
        await start_engine(held, holder.runtime, nothing_more)


async def _reattach(
    holder: Holder, acknowledged: Acknowledged, open_turn: AcknowledgedTurn | None
) -> tuple[EngineState, str | None]:
    """``kind.attach`` where the compute is up: the engine's state and the message of the kind's report of its end.

    An engine turn the log holds open is held before ``attach`` is called: the kind may take that turn up by its frame
    from inside it. A report during the call is read as ``gone``, whatever the member returned.
    """
    held = holder.held
    if not await running_handle(held):
        return "gone", None
    if open_turn is not None and open_turn.frame_id is not None:
        await resume_engine_turn(holder, open_turn.turn, open_turn.frame_id)
    held.engine_gone_at_attach = None
    held.engine_call = "attach"
    try:
        engine_state = await held.kind.attach(holder.runtime, acknowledged)
    finally:
        held.engine_call = None
    reported, held.engine_gone_at_attach = held.engine_gone_at_attach, None
    if reported is not None:
        engine_state = "gone"
    held.engine_up = engine_state != "gone"
    return engine_state, reported


async def _write_engine_found_gone(held: HeldSession, reported: str | None) -> bool:
    """The loss of an engine the take-over found gone, in one fenced write, with the session's one ``error``.

    Its message is the kind's ``reported`` one; with none, the platform's own text where work is open, and nothing
    written where none is: no end read, only an engine down. Whether the loss was written.
    """
    async with held.fenced() as write:
        record = await held.reread(write)
        if reported is None and not record.open_work:
            return False
        await write_engine_loss(held, write, GONE_AT_TAKE_OVER if reported is None else reported)
    return True


async def _finish_open_turn(holder: Holder, open_turn: AcknowledgedTurn, engine_state: EngineState) -> bool:
    """Go on with the turn the lost holder left open where the engine still runs it; else end it ``worker lost``.

    Whether its ``worker lost`` end was written.
    """
    held = holder.held
    still_open = held.record.state in {"running", "waiting"}
    if still_open and engine_state == "mid_turn":
        if open_turn.frame_id is None:
            await resume_turn(holder, open_turn.turn)
        return False
    held.turn = None
    if not still_open:
        return False
    number = open_turn.turn

    async def worker_lost(write: SessionWrite) -> None:
        message = f"turn {number} was lost with its worker"
        await write.append(held.session_id, number, "error", {"code": "worker_lost", "message": message})

    end = TurnEnd(
        number=number,
        command_id=await _taken_turn_command(held, open_turn),
        run_id=turn_run_id(held.session_id, number),
        ended={"stopped": True, "cause": "worker lost", "duration_ms": 0},
        outcome="aborted",
        usage=await _logged_usage(held.session_id, number),
        connections=None,
        asks_cause="worker lost",
        done=False,
    )
    await write_turn_end(held, lambda: end, also=worker_lost)
    return True


async def _taken_turn_command(held: HeldSession, open_turn: AcknowledgedTurn) -> int:
    """The command of the turn the log holds open: its input's or its frame's engine turn, taken and not done."""
    row = await input_of_turn(held.session_id, open_turn.turn)
    for command in await pending_commands(held.session_id):
        if command.taken_at is None:
            continue
        if row is not None and command.kind == "input" and command.payload.get("input_id") == row.input_id:
            return command.id
        if row is None and command.kind == "engine_turn" and command.payload.get("frame_id") == open_turn.frame_id:
            return command.id
    raise LookupError(f"session {held.session_id}: no taken command opened turn {open_turn.turn}")


async def _logged_usage(session_id: str, number: int) -> TokenUsage | None:
    """The turn ``number``'s own usage the kind reported, as the log holds it: a work's is never it."""
    usage = await newest_event(session_id, "usage", turn=number)
    return None if usage is None else reported_usage(usage.data)


__all__ = ["execute_open", "logged_acknowledgement", "open_reach", "take_over"]
