"""The open — the session's first command — and the take-over a holder makes before it executes anything.

Every step of the open is idempotent over the kept disks and is run again from the record's facts:
a ledger row says the create happened, ``built_version`` that the build did, ``session.opened``
not yet written that the engine's start is run again before it. The take-over ends what a lost
holder held alone — its bridge calls in flight, its engine turns written and not taken — then
reattaches where the compute is up.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import Acknowledged, AcknowledgedTurn, EngineState
from tai42_contract.monitoring import TokenUsage

from tai42_skeleton.operations.sessions.pinned_template import template_at
from tai42_skeleton.sessions.actor.bridge import BridgeCallMade, arguments_digest, end_bridge_call, lost_result
from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError, bring_compute_up, running_handle
from tai42_skeleton.sessions.actor.engine import start_engine
from tai42_skeleton.sessions.actor.failure import close_open_work, command_done, fail_session, nothing_more
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.turn_binds import session_identity
from tai42_skeleton.sessions.actor.turn_end import TurnEnd, reported_usage, write_turn_end
from tai42_skeleton.sessions.log import LoggedEvent, read_events_after
from tai42_skeleton.sessions.queue import Command, pending_commands
from tai42_skeleton.sessions.tool_reach import compute_tool_reach, keep_tool_reach
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


async def build_workspace(holder: Holder, *, failure_code: str, previous_version: int | None) -> None:
    """Run ``kind.build`` where ``built_version`` differs from ``agent_version`` and record the version it built.

    ``previous_version`` is the version the workspace's files were last built from: the record's
    ``built_version``, or a fork's source's. The sources are read through the one check first.
    """
    held = holder.held
    record = held.record
    if record.built_version == record.agent_version:
        return
    await check_build_sources(held, held.template)
    previous = None if previous_version is None else await template_at(record.agent, previous_version)
    try:
        await held.kind.build(holder.runtime, held.template, previous)
    except Exception as exc:
        raise StepFailedError(failure_code, str(exc) or type(exc).__name__) from exc
    async with held.fenced() as write:
        await write.set(held.session_id, built_version=record.agent_version)
    await held.reread()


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


def acknowledged_from(events: list[LoggedEvent]) -> Acknowledged:
    """What the log holds of the engine's frames: the newest ``frame_id`` and the turn it holds open."""
    newest_frame = next((event.frame_id for event in reversed(events) if event.frame_id is not None), None)
    open_turn: AcknowledgedTurn | None = None
    for event in events:
        if event.event == "turn.started":
            open_turn = AcknowledgedTurn(turn=event.turn, frame_id=event.frame_id)
        elif event.event == "turn.ended" and open_turn is not None and event.turn == open_turn.turn:
            open_turn = None
    return Acknowledged(frame_id=newest_frame, turn=open_turn, asks=[])


async def _answer_lost_calls(holder: Holder, events: list[LoggedEvent]) -> None:
    """End every call the log holds no ``bridge.result`` for as lost, under the turn it acted for."""
    from tai42_skeleton.sessions.actor.turns import bridge_event_writer, turn_run_id

    answered = {event.data.get("call_id") for event in events if event.event == "bridge.result"}
    for event in events:
        if event.event != "bridge.call" or event.data["call_id"] in answered:
            continue
        call_id = str(event.data["call_id"])
        made = BridgeCallMade(
            call_id=call_id, name=str(event.data["name"]), arguments_digest=arguments_digest(event.data["arguments"])
        )
        await end_bridge_call(
            bridge_event_writer(holder, event.turn),
            turn_run_id(holder.held.session_id, event.turn),
            made,
            lost_result(call_id),
        )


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
    """End what a lost holder held alone, then reattach where the compute is up and end a turn no engine runs."""
    held = holder.held
    record = await held.reread()
    if record.state in {"opening", "closed"}:
        return
    events = await read_events_after(held.session_id, 0, limit=1_000_000)
    await _answer_lost_calls(holder, events)
    async with held.fenced() as write:
        await _refuse_lost_engine_turns(holder, write)
    acknowledged = acknowledged_from(events)
    open_turn = acknowledged.turn if record.state in {"running", "waiting"} else None
    engine_state = await _reattach(holder, acknowledged, open_turn)
    record = await held.reread()
    if open_turn is not None:
        await _finish_open_turn(holder, open_turn, engine_state, events)
    if engine_state == "gone" and record.open_work:
        async with held.fenced() as write:
            await close_open_work(held, write, "engine gone")
            await write.append(
                held.session_id,
                0,
                "error",
                {"code": "engine_gone", "message": "the engine ended before its open work did"},
            )
    await held.reread()
    if engine_state == "gone" and held.record.keep_running and held.sandbox is not None and held.record.state == "idle":
        await start_engine(held, holder.runtime, nothing_more)


async def _reattach(holder: Holder, acknowledged: Acknowledged, open_turn: AcknowledgedTurn | None) -> EngineState:
    """``kind.attach`` where the compute is up; an engine turn the log holds open is held before it is called.

    The kind may take that turn up by its frame from inside ``attach``.
    """
    from tai42_skeleton.sessions.actor.engine_turns import resume_engine_turn

    held = holder.held
    if not await running_handle(held):
        return "gone"
    if open_turn is not None and open_turn.frame_id is not None:
        await resume_engine_turn(holder, open_turn.turn, open_turn.frame_id)
    engine_state = await held.kind.attach(holder.runtime, acknowledged)
    held.engine_up = engine_state != "gone"
    return engine_state


async def _finish_open_turn(
    holder: Holder, open_turn: AcknowledgedTurn, engine_state: EngineState, events: list[LoggedEvent]
) -> None:
    """Go on with the turn the lost holder left open where the engine still runs it; else end it ``worker lost``."""
    from tai42_skeleton.sessions.actor.turns import resume_turn, turn_run_id

    held = holder.held
    still_open = held.record.state in {"running", "waiting"}
    if still_open and engine_state == "mid_turn":
        if open_turn.frame_id is None:
            await resume_turn(holder, open_turn.turn)
        return
    held.turn = None
    if not still_open:
        return
    number = open_turn.turn

    async def worker_lost(write: SessionWrite) -> None:
        message = f"turn {number} was lost with its worker"
        await write.append(held.session_id, number, "error", {"code": "worker_lost", "message": message})

    await write_turn_end(
        held,
        TurnEnd(
            number=number,
            command_id=await _taken_turn_command(held),
            run_id=turn_run_id(held.session_id, number),
            ended={"stopped": True, "cause": "worker lost", "duration_ms": 0},
            outcome="aborted",
            usage=_logged_usage(events, number),
            connections=None,
        ),
        also=worker_lost,
    )


async def _taken_turn_command(held: HeldSession) -> int:
    """The command of the turn the log holds open: the one input or engine turn taken and not done."""
    taken = [
        command.id
        for command in await pending_commands(held.session_id)
        if command.kind in {"input", "engine_turn"} and command.taken_at is not None
    ]
    if len(taken) != 1:
        raise LookupError(f"session {held.session_id}: the open turn's command is not one taken command: {taken}")
    return taken[0]


def _logged_usage(events: list[LoggedEvent], number: int) -> TokenUsage | None:
    """The usage the kind reported for turn ``number``, as the log holds it."""
    for event in reversed(events):
        if event.event == "usage" and event.turn == number:
            return reported_usage(event.data)
    return None


__all__ = ["acknowledged_from", "build_workspace", "execute_open", "open_reach", "take_over"]
