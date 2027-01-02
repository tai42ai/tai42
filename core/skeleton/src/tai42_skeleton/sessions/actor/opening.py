"""The open — the session's first command — and the take-over a holder makes before it executes anything.

Every step of the open is idempotent over the kept disks and is run again from the record's facts:
a ledger row says the create happened, ``built_version`` that the build did, ``session.opened``
not yet written that the engine's start is run again before it. The take-over ends what a lost
holder held alone — its bridge calls in flight, the kind's asks it logged and never persisted, its
engine turns written and not taken — then holds the turn the record holds open and reattaches where the compute is
up. A turn it ends ``worker lost`` leaves its command taken: the drain finishes it, with what it owes an address. The
kind's report of its engine's end during ``attach`` is read as ``attach``'s answer ``gone``, whatever the member
returned.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import Acknowledged, AcknowledgedAsk, AcknowledgedTurn, EngineState, ResolvedInput
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.interactions.session_ask import session_ask_held
from tai42_skeleton.runs.nested_calls import arguments_digest
from tai42_skeleton.sessions.actor.ask_ends import withdraw_call_asks, withdraw_unheld_asks
from tai42_skeleton.sessions.actor.bridge import BridgeCallMade, end_bridge_call, lost_result
from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError, bring_compute_up, running_handle
from tai42_skeleton.sessions.actor.engine import engine_wanted_between_turns, start_engine
from tai42_skeleton.sessions.actor.engine_gone import write_engine_loss
from tai42_skeleton.sessions.actor.engine_turns import resume_engine_turn
from tai42_skeleton.sessions.actor.failure import append_failure, command_done, fail_session, nothing_more
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.route_turns import settle_lost_route_turn, take_back_route_turn
from tai42_skeleton.sessions.actor.turn_binds import bound_session_identity
from tai42_skeleton.sessions.actor.turn_end import TurnEnd, logged_usage, write_turn_end
from tai42_skeleton.sessions.actor.turns import bridge_end_writer, hold_input_turn, launch_turn
from tai42_skeleton.sessions.actor.workspace_build import build_workspace
from tai42_skeleton.sessions.log import (
    newest_frame_id,
    open_turn_started,
    pending_asks,
    unanswered_bridge_calls,
    unhanded_asks,
)
from tai42_skeleton.sessions.queue import Command, pending_engine_turns
from tai42_skeleton.sessions.tool_reach import compute_tool_reach, keep_tool_reach
from tai42_skeleton.sessions.turn_runs import turn_runs_or_waits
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
        await build_workspace(holder, failure_code="open_failed", built_from=held.record)
    except StepFailedError as failure:
        await fail_session(held, failure.code, failure.message, done)
        return
    try:
        reach = await open_reach(held)
    except IdentityBindError as unbound:
        await fail_session(held, "open_failed", error_text(unbound), done)
        return
    if record.keep_running and not await start_engine(held, holder.runtime, done):
        return
    async with held.fenced() as write:
        await write_opened(held, write, reach)
        await done(write)
    await held.reread()


async def write_opened(held: HeldSession, write: SessionWrite, reach: list[str]) -> None:
    """Write the session idle, its ``session.opened`` and the tool ``reach`` the open keeps."""
    await write.set(held.session_id, state="idle")
    opened = await held.reread(write)
    await write.append(held.session_id, 0, "session.opened", opened.model_dump(mode="json"))
    await keep_tool_reach(write, held.session_id, reach)


async def open_reach(held: HeldSession) -> list[str]:
    """The tool reach an open keeps, under the session's own identity.

    Raises :class:`IdentityBindError` for the ``engine`` door where that identity cannot be bound.
    """
    return await compute_tool_reach(held.template, await bound_session_identity(held.record))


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
        digest = arguments_digest(event.data["arguments"]) if "arguments" in event.data else None
        made = BridgeCallMade(call_id=call_id, name=str(event.data["name"]), arguments_digest=digest)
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
    for command in await pending_engine_turns(holder.held.session_id):
        if command.taken_at is None:
            frame_id = command.payload.get("frame_id")
            message = f"engine turn {frame_id} was lost with its worker"
            await append_failure(write, holder.held.session_id, 0, "error", "engine_turn_refused", message)
            await write.done(command.id)


async def take_over(holder: Holder) -> None:
    """End what a lost holder held alone, then reattach where the compute is up and end a turn no engine runs.

    The turn the record holds open is held before the compute is read and through the whole take-over: the kind may
    take an engine turn up by its frame from inside ``attach``, a report of the engine's end once ``attach`` returned
    is kept on the turn, and every end of it is the one end write's. An engine ``attach`` found gone whose end the
    take-over wrote is the drain's to decide by the one rule; one that keeps an engine up brings it up again here.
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
    open_turn = acknowledged.turn if turn_runs_or_waits(record) else None
    resumed = None if open_turn is None else await _hold_open_turn(holder, open_turn)
    engine_state, reported = await _reattach(holder, acknowledged)
    await held.reread()
    turn_ended = open_turn is not None and await _finish_open_turn(holder, engine_state, resumed)
    if engine_state == "gone":
        loss_written = await _write_engine_found_gone(held, reported)
        if turn_ended or loss_written:
            held.engine_found_gone = True
    await held.reread()
    if (
        engine_state == "gone"
        and held.sandbox is not None
        and held.record.state == "idle"
        and engine_wanted_between_turns(held)
    ):
        await start_engine(held, holder.runtime, nothing_more)


async def _hold_open_turn(holder: Holder, open_turn: AcknowledgedTurn) -> ResolvedInput | None:
    """Hold the turn the record holds open: the input an input turn's launch runs; ``None`` for an engine turn."""
    if open_turn.frame_id is not None:
        await resume_engine_turn(holder, open_turn.turn, open_turn.frame_id)
        return None
    return await hold_input_turn(holder, open_turn.turn)


async def _reattach(holder: Holder, acknowledged: Acknowledged) -> tuple[EngineState, str | None]:
    """``kind.attach`` where the compute is up: the engine's state and the message of the kind's report of its end.

    A report during the call is read as ``gone``, whatever the member returned. An engine found up holds credentials
    whose expiry this holder does not know: their renewal is due at once.
    """
    held = holder.held
    if not await running_handle(held):
        return "gone", None
    held.engine_gone_at_attach = None
    with held.engine_call_in_flight("attach"):
        engine_state = await held.kind.attach(holder.runtime, acknowledged)
    reported, held.engine_gone_at_attach = held.engine_gone_at_attach, None
    if reported is not None:
        engine_state = "gone"
    held.engine_up = engine_state != "gone"
    if held.engine_up:
        held.credentials_due = datetime.now(UTC)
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


async def _finish_open_turn(holder: Holder, engine_state: EngineState, resumed: ResolvedInput | None) -> bool:
    """Go on with the held turn where the engine still runs it; else end it ``worker lost``.

    An input turn gone on with is launched on ``resumed``, its end applying the binding stored with its input; one
    ended has what that binding held settled on its replies and the route's handing of its message taken back first.
    Whether its ``worker lost`` end was written. A turn not gone on with is no longer held, however its end went.
    """
    held = holder.held
    turn = held.turn
    still_open = turn_runs_or_waits(held.record)
    if turn is not None and still_open and engine_state == "mid_turn":
        if resumed is not None:
            await launch_turn(holder, turn, resumed)
        return False
    try:
        if turn is None or not still_open:
            return False
        number = turn.number

        async def worker_lost(write: SessionWrite) -> None:
            message = f"turn {number} was lost with its worker"
            await append_failure(write, held.session_id, number, "error", "worker_lost", message)

        end = TurnEnd(
            number=number,
            command_id=turn.command_id,
            run_id=turn.run_id,
            ended={"stopped": True, "cause": "worker lost", "duration_ms": 0},
            outcome="aborted",
            error=None,
            usage=await logged_usage(held.session_id, number),
            asks_cause="worker lost",
            done=False,
        )
        await settle_lost_route_turn(held, turn)
        await take_back_route_turn(turn)
        await write_turn_end(held, turn, lambda: end, also=worker_lost)
        return True
    finally:
        held.turn = None


__all__ = ["execute_open", "logged_acknowledgement", "open_reach", "take_over"]
