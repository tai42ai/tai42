"""A turn: the input's execution, the turn's events read to their end, the stop, an answer's hand-off, a work's acts.

An input runs only on a session that has not ended when its turn would start: the wake, the build, the engine's start
and the credentials' placement it needs come first, each of them dropping the input where it fails, or ``engine gone``
in the write of the kind's report of its engine's end during them, and the input is taken in the write of its
``turn.started``, where a kind's ``fail`` pending then is executed instead and drops it, and so does a route's stop
naming the input (``superseded``). The input is shaped before that
write (:mod:`.route_turns`): an input its route delivered is caught up with its thread, built by the route's start
program and run under the route's state binding, and the input it leaves and that binding are written on the input
record in the ``turn.started`` write; one its start program built none for is dropped ``no input`` in that write
instead. An input its door shaped at its fire is handed the input written with it, under the binding written with
it. A shaping, or a step after it, that fails writes its ``error`` and ends the turn failed before the kind runs, and a
turn stopped by then ends as its stop ends it, the kind never called. Every event the kind yields is checked against the
vocabulary and for what the log can hold; a live-only event, a delta of the message or of the reasoning, reaches the
live stream alone.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from tai42_contract.agent_kinds import (
    BridgeCallResult,
    ErrorEvent,
    KindEvent,
    ResolvedInput,
    ToolBridge,
)
from tai42_contract.monitoring import TokenUsage
from tai42_kit.interactions.start_program import StartProgramError
from tai42_kit.sessions.credentials import CREDENTIAL_UNRESOLVED, CredentialUnresolvedError
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.authz.execution import rebuild_door_identity, rebuild_execution_identity
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.interactions.asker_context import SessionAsker
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor.address_replies import (
    finish_answered,
    input_address,
    resend_resumed_finals,
    send_turn_final,
)
from tai42_skeleton.sessions.actor.ask_ends import withdraw_work_asks
from tai42_skeleton.sessions.actor.bridge import (
    ActingTurn,
    BridgeEndWriter,
    BridgeEventWriter,
    SessionBridge,
    unstored_result,
)
from tai42_skeleton.sessions.actor.compute import StepFailedError, wake_compute
from tai42_skeleton.sessions.actor.engine import place_credentials, resolve_credentials
from tai42_skeleton.sessions.actor.engine import start_engine as start_engine_rule
from tai42_skeleton.sessions.actor.engine_gone import ENGINE_ENDED_BEFORE_TURN
from tai42_skeleton.sessions.actor.engine_step import EngineStep, needing_engine
from tai42_skeleton.sessions.actor.failure import (
    Ending,
    append_failure,
    command_done,
    command_unapplied,
    execute_pending_fail,
    fail_session,
    failed_code,
    failed_refusal,
    nothing_more,
    write_error,
)
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn, TurnBind, turn_principal
from tai42_skeleton.sessions.actor.inbox import resolve_attachments
from tai42_skeleton.sessions.actor.input_drop import NO_INPUT_CAUSE, dropping
from tai42_skeleton.sessions.actor.input_stop import execute_input_stop, superseded_at_turn_start
from tai42_skeleton.sessions.actor.kind_events import event_refusal
from tai42_skeleton.sessions.actor.route_turns import (
    TurnShaping,
    end_turn_binding,
    hand_route_turn,
    shape_turn_input,
    take_back_route_turn,
)
from tai42_skeleton.sessions.actor.started_turns import answer_started
from tai42_skeleton.sessions.actor.turn_binds import turn_bind
from tai42_skeleton.sessions.actor.turn_conversion import convert_turn_files
from tai42_skeleton.sessions.actor.turn_end import (
    TurnEnd,
    logged_failure,
    logged_usage,
    reported_usage,
    write_turn_end,
)
from tai42_skeleton.sessions.actor.turn_names import held_names_for_turn
from tai42_skeleton.sessions.actor.turn_stop import (
    ENGINE_GONE_CAUSE,
    engine_end_reported,
    stop_turn,
    stopped_at_engine_end,
    stopped_or_due_at_engine_end,
)
from tai42_skeleton.sessions.actor.workspace_build import build_workspace
from tai42_skeleton.sessions.ended import has_ended, state_read
from tai42_skeleton.sessions.input_binding import InputBindingError
from tai42_skeleton.sessions.inputs import InputRecord, input_of_turn, read_input
from tai42_skeleton.sessions.log import LIVE_ONLY_EVENTS, LoggedEvent, bridge_result_of
from tai42_skeleton.sessions.queue import Command
from tai42_skeleton.sessions.store import newest_event_seq
from tai42_skeleton.sessions.streams import publish_delta
from tai42_skeleton.sessions.tool_reach import compute_tool_reach, keep_tool_reach
from tai42_skeleton.sessions.turn_rows import turn_run_id, turn_start
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


async def execute_input(holder: Holder, command: Command) -> None:
    """Run the input's turn, or drop it where the session ended or a step before its turn fails.

    The whole execution up to the turn's start is the step needing the engine.
    """
    held = holder.held
    async with needing_engine(held, dropping(holder, command, ENGINE_GONE_CAUSE)) as step:
        row = await read_input(command.payload["input_id"])
        started = await _step_to_turn(holder, command, row, step)
    if started is None:
        answer_started(command.id, None)
        return
    turn, shaping = started
    answer_started(command.id, turn.number)
    await _launch(holder, turn, lambda: _opened_input(holder, turn, shaping))


async def _opened_input(holder: Holder, turn: RunningTurn, shaping: TurnShaping) -> ResolvedInput | None:
    """The input the kind's turn runs on as its shaping left it: its files converted, then placed, then the handing.

    The working sign of the message a route brought is on from before the conversion.

    A shaping or a step that fails ends the turn failed before the kind runs (:func:`_end_failed_before_kind`), and a
    turn stopped by then ends as its stop ends it, its handing taken back (:func:`_end_stopped_before_kind`), no file
    placed where the stop came before their placing: ``None``.
    """
    held = holder.held
    if shaping.failure is not None:
        await _end_failed_before_kind(holder, turn, shaping.failure)
        return None
    try:
        if shaping.opened is not None:
            shaping.opened.start_sign()
        resolved = await _placed_input(held, turn, shaping)
        if resolved is not None:
            await hand_route_turn(turn, shaping.opened)
    except Exception as exc:
        await _end_failed_before_kind(holder, turn, exc)
        return None
    if resolved is None or stopped_or_due_at_engine_end(turn):
        await take_back_route_turn(turn)
        turn.stopped_before_kind = True
        await _end_stopped_before_kind(holder, turn)
        return None
    return resolved


async def _placed_input(held: HeldSession, turn: RunningTurn, shaping: TurnShaping) -> ResolvedInput | None:
    """The turn's input, its files converted and placed; ``None``, none placed, for a turn stopped before that."""
    converted = await convert_turn_files(held, turn, shaping)
    if converted is None:
        return None
    return await resolve_attachments(held, turn.number, shaping.input, converted.lines, converted.gone)


async def _end_failed_before_kind(holder: Holder, turn: RunningTurn, failure: Exception) -> None:
    """Write ``failure`` as the turn's ``error``, its code naming the step that failed, and end it failed."""
    await write_turn_failure(holder, turn, _failure_code(failure), error_text(failure))
    await end_turn(holder, turn, usage=None)


async def write_turn_failure(holder: Holder, turn: RunningTurn, code: str, message: str) -> None:
    """Write the platform's ``error`` the turn fails by, and keep the text it holds on the turn in the same write."""
    held = holder.held
    async with held.fenced() as write:
        turn.failed_by = await append_failure(
            write, held.session_id, turn.number, "error", code, message, fails_turn=True
        )


def _failure_code(failure: Exception) -> str:
    if isinstance(failure, InputBindingError):
        return "state_binding_failed"
    if isinstance(failure, StartProgramError):
        return "start_program_failed"
    return "turn_failed"


async def _end_stopped_before_kind(holder: Holder, turn: RunningTurn) -> None:
    """End a turn its stop, or the engine's end the kind reported, reached before ``kind.turn``, as the stop ends it."""
    await end_turn(holder, turn, usage=await logged_usage(holder.held.session_id, turn.number))


async def _step_to_turn(
    holder: Holder, command: Command, row: InputRecord, step: EngineStep
) -> tuple[RunningTurn, TurnShaping] | None:
    """The input's step: its turn with the input's shaping, or ``None``.

    In order: its identity, the names its template holds, the wake, the build, the engine, the credentials, the shaping.
    """
    identity = await _input_identity(holder, command, row, step)
    if identity is None:
        return None
    done = row.reply_to is None
    if await held_names_for_turn(holder.held, command, step, done=done) is not None:
        return None
    drop_failed = step.ending(dropping(holder, command, "failed"))
    if not await ready_for_turn(holder, drop_failed):
        return None
    if await credentials_for_turn(holder, command, identity, step, drop_failed, done=done) is not None:
        return None
    return await _start_turn(holder, command, row, identity, step)


async def _input_identity(holder: Holder, command: Command, row: InputRecord, step: EngineStep) -> Any | None:
    """The identity the input's turn runs under; ``None`` where the step ended at its reads.

    It ends dropping the input where the session ended or the input's key is revoked; where the owner cannot be bound,
    the command is left unapplied and the session fails, the failure written alone where the step ended already.
    """
    held = holder.held
    record = await held.reread()
    if has_ended(record, _now()):
        cause = "expired" if state_read(record, _now()) == "expired" else "closed"
        await step.end(held, dropping(holder, command, cause))
        return None
    key_identity = None
    if row.key is not None:
        key_identity = await rebuild_execution_identity(row.key)
        if key_identity is None:
            await step.end(held, dropping(holder, command, "key revoked"))
            return None
    identity = key_identity
    if identity is None:
        try:
            identity = await rebuild_door_identity(record.owner, door=row.door)
        except IdentityBindError as unbound:
            message = error_text(unbound)
            answers = row.reply_to is not None
            finished_elsewhere = step.taken or answers
            await step.end(held, command_unapplied(command, held.token, "owner_unbound", message, done=not answers))
            ending = nothing_more if finished_elsewhere else command_done(command, held.token)
            await fail_session(held, "input_failed", message, ending)
            return None
    if step.taken:
        return None
    return identity


async def credentials_for_turn(
    holder: Holder, command: Command, identity: Any, step: EngineStep, ending: Ending, *, done: bool = True
) -> str | None:
    """Resolve the kind's credentials fresh and have the kind place them; the refusal's text, or ``None``.

    A resolution that refuses leaves the command unapplied with its ``error {code: "credential_unresolved"}`` —
    done unless ``done`` is false — and the session as it is; a placement that fails on a session that has not
    ended fails it with ``ending``. Each is the ``step``'s ending; a step the kind's report of its engine's end ended
    is refused as an engine that ended before the turn opened.
    """
    held = holder.held
    try:
        await resolve_credentials(held, identity)
    except CredentialUnresolvedError as exc:
        await step.end(held, command_unapplied(command, held.token, CREDENTIAL_UNRESOLVED, error_text(exc), done=done))
        return ENGINE_ENDED_BEFORE_TURN if step.taken_at_engine_end else error_text(exc)
    if not await place_credentials(held, holder.runtime, ending):
        return ENGINE_ENDED_BEFORE_TURN if step.taken_at_engine_end else failed_refusal(await failed_code(held))
    return None


async def ready_for_turn(holder: Holder, ending: Ending) -> bool:
    """Wake the compute and build where needed, then bring the engine up.

    ``False`` where the step ended: a failure, or the step taken at the kind's report of its engine's end.
    """
    held = holder.held
    try:
        await wake_compute(held, failure_code="wake_failed")
        await build_workspace(holder, failure_code="wake_failed", built_from=held.record)
    except StepFailedError as failure:
        await fail_session(held, failure.code, failure.message, ending)
        return False
    return await start_engine_rule(held, holder.runtime, ending)


async def _start_turn(
    holder: Holder, command: Command, row: InputRecord, identity: Any, step: EngineStep
) -> tuple[RunningTurn, TurnShaping] | None:
    """Shape the input, then take it in the write of its ``turn.started``; ``None`` where the step ended before it."""
    held = holder.held
    reach = await compute_tool_reach(held.template, identity)
    shaping = await shape_turn_input(held, row, identity)
    held.read_stop()
    turn = await _write_turn_start(holder, command, row, identity, step, shaping, reach)
    if turn is None:
        return None
    await held.reread()
    held.turn_binds[turn.number] = TurnBind(door=row.door, identity=identity, reach=reach, retry=held.template.retry)
    held.turn = turn
    return turn, shaping


async def _write_turn_start(
    holder: Holder,
    command: Command,
    row: InputRecord,
    identity: Any,
    step: EngineStep,
    shaping: TurnShaping,
    reach: list[str],
) -> RunningTurn | None:
    """Take the input in the write of its ``turn.started``: its turn, or ``None`` where the step ended before it.

    The shaped input and the binding its turn runs under are written on the input record in that write; an input its
    route's start program built none for is dropped ``no input`` in it instead.
    """
    held = holder.held
    async with held.fenced() as write:
        if step.taken:
            return None
        record = await held.reread(write)
        if has_ended(record, await write.now()):
            await step.ending(dropping(holder, command, "expired"))(write)
            return None
        if await execute_pending_fail(held, write, step.ending(dropping(holder, command, "failed"))):
            return None
        if await superseded_at_turn_start(holder, write, command, step):
            return None
        if shaping.no_input:
            await step.ending(dropping(holder, command, NO_INPUT_CAUSE))(write)
            return None
        number = await next_turn_number(write, held.session_id)
        turn = RunningTurn(
            number=number,
            command_id=command.id,
            input_id=row.input_id,
            door=row.door,
            principal=turn_principal(held.record, identity),
            key=row.key,
            run_id=turn_run_id(held.session_id, number),
            started_at=_now(),
            address=input_address(row),
            bound=shaping.bound,
        )
        step.started(turn)
        await open_turn_row(held, write, turn)
        await write.take(command.id, held.token)
        await write.set_input_turn(row.input_id, number, shaped=shaping.shaped, binding=shaping.binding)
        await write.append(held.session_id, number, "turn.started", {"input_id": row.input_id})
        await write.set(held.session_id, state="running", last_turn_at=await write.now())
        await keep_tool_reach(write, held.session_id, reach)
    return turn


async def launch_turn(holder: Holder, turn: RunningTurn, resolved: ResolvedInput) -> None:
    """Go on with the input's turn another holder left open, on the kind in the turn's own task, on ``resolved``.

    A turn the kind reported its engine's end during by then ends as the stop ends it, and ``kind.turn`` is never
    called; a turn a door stopped by then has its events read on to their end, as every stopped turn's. The usage the
    log already holds of the turn is the turn's until the kind reports a newer one.
    """

    async def resumed() -> ResolvedInput | None:
        if engine_end_reported(turn):
            await _end_stopped_before_kind(holder, turn)
            return None
        return resolved

    await _launch(holder, turn, resumed, usage=await logged_usage(holder.held.session_id, turn.number))


async def _launch(
    holder: Holder,
    turn: RunningTurn,
    opened: Callable[[], Awaitable[ResolvedInput | None]],
    *,
    usage: TokenUsage | None = None,
) -> None:
    """Run the turn on the kind in the turn's own task, on the input ``opened`` gives there; ``None`` runs none.

    ``usage`` is the turn's until the kind reports a newer one.
    """
    turn.task = asyncio.create_task(_run_turn(holder, turn, opened, usage))


async def next_turn_number(write: SessionWrite, session_id: str) -> int:
    """The next turn number of the session: a number is never given twice."""
    cursor = await write.execute(
        "SELECT COALESCE(MAX(turn), 0) + 1 FROM session_events WHERE session_id = %s AND event = 'turn.started'",
        (session_id,),
    )
    (number,) = await cursor.fetchone()
    return int(number)


async def open_turn_row(held: HeldSession, write: SessionWrite, turn: RunningTurn) -> None:
    """Open the turn's row on the runs index in ``write``, under the turn's door and principal.

    Its connections are the ones the turn's credentials were resolved from: no other are resolved while it runs.
    """
    await get_run_index_store().insert_start_in(
        write.conn,
        turn.run_id,
        kind="turn",
        door=turn.door,
        principal=turn.principal,
        key=turn.key,
        tool_name=None,
        preset_name=None,
        preset_version=None,
        trace_id=None,
        interaction_id=None,
        started_at=turn.started_at.isoformat(),
        session_id=held.session_id,
        turn=turn.number,
        connections=held.credential_record,
    )


async def _run_turn(
    holder: Holder,
    turn: RunningTurn,
    opened: Callable[[], Awaitable[ResolvedInput | None]],
    usage: TokenUsage | None,
) -> None:
    """Open the turn's input, read its events on to their end, then end the turn; a raise fails it (``fail_turn``).

    ``opened`` gives ``None`` where it ended the turn before the kind runs; ``usage`` is the turn's until the kind
    reports a newer one.
    """
    held = holder.held
    try:
        resolved = await opened()
        if resolved is None:
            return
        events = held.kind.turn(holder.runtime, resolved)
        try:
            async for event in events:
                refusal = event_refusal(held.kind.name, event)
                if refusal is not None:
                    await write_turn_failure(holder, turn, "event_refused", refusal)
                    break
                usage = await write_kind_event(holder, turn.number, event, work_id=None) or usage
        except Exception as exc:
            await write_turn_failure(holder, turn, "turn_failed", error_text(exc))
        finally:
            aclose = getattr(events, "aclose", None)
            if aclose is not None:
                await aclose()
        await end_turn(holder, turn, usage=usage)
    except Exception as exc:
        fail_turn(holder, turn, exc)


def fail_turn(holder: Holder, turn: RunningTurn, failure: Exception) -> None:
    """Record ``failure`` as the turn's and end the hold on it: the next holder finishes the turn from the log."""
    turn.failure = failure
    holder.held.end_hold_on(failure)


def _keep_failure(held: HeldSession, number: int, event: KindEvent) -> None:
    """Keep on the running turn ``number`` the text of ``event`` where it is an ``error`` that fails the turn."""
    turn = held.turn
    if turn is not None and turn.number == number and isinstance(event, ErrorEvent) and event.data.fails_turn:
        turn.failed_by = event.data.message


async def write_kind_event(holder: Holder, turn: int, event: KindEvent, *, work_id: str | None) -> TokenUsage | None:
    """Write one checked kind event of ``turn``, waking the holder where it ends an open work; its usage, if any.

    An event of the open work ``work_id`` is stamped with it, and a work's ``usage`` is added to its turn's row in the
    same write; the turn's own ``error`` that fails it is kept on the running turn in its write. A delta is published
    unlogged, outside the fence, in an act through the hold (``acting``) as a fenced write is.
    """
    held = holder.held
    data = event.data.model_dump(mode="json")
    if event.event in LIVE_ONLY_EVENTS:
        async with held.acting():
            delta = LoggedEvent(held.session_id, None, turn, _now(), event.event, data, event.frame_id, work_id)
            await publish_delta(delta, await newest_event_seq(held.session_id))
        return None
    async with held.fenced() as write:
        record = await held.reread(write)
        logged = await write.append(held.session_id, turn, event.event, data, event.frame_id, work_id=work_id)
        if work_id is None:
            _keep_failure(held, turn, event)
        if event.event == "usage" and work_id is not None:
            await get_run_index_store().add_usage_in(
                write.conn, turn_run_id(held.session_id, turn), reported_usage(data)
            )
        if event.event == "background.started":
            await write.set(held.session_id, open_work={**record.open_work, data["work_id"]: turn})
        elif event.event == "background.finished":
            remaining = {key: value for key, value in record.open_work.items() if key != data["work_id"]}
            await write.set(held.session_id, open_work=remaining, last_work_at=await write.now())
            if data["work_id"] in record.open_work:
                # A work that is not open has no ask pending on it.
                await withdraw_work_asks(held, write, {data["work_id"]: record.open_work[data["work_id"]]})
    await held.reread()
    running = held.turn
    if event.event == "message.final" and work_id is None and running is not None and running.number == turn:
        try:
            await send_turn_final(held, running, logged)
        except Exception as exc:
            # The final is committed: the next holder takes the turn up and sends it again.
            fail_turn(holder, running, exc)
            raise
    if event.event == "background.finished":
        holder.poke()
    return reported_usage(data) if event.event == "usage" else None


def turn_ended_data(turn: RunningTurn, duration_ms: int) -> dict[str, Any]:
    """The turn's ``turn.ended`` data: whether stopped, its stop's cause, its length, its end's origin kind.

    The cause is written where its stop names one, ``stopped_before_kind`` where the stop came before the kind ran on
    the turn's input, the origin kind where its open named none and its end names one.
    """
    data: dict[str, Any] = {"stopped": turn.stopped, "duration_ms": duration_ms}
    if turn.ended_cause is not None:
        data["cause"] = turn.ended_cause
    if turn.stopped_before_kind:
        data["stopped_before_kind"] = True
    if turn.ended_origin_kind is not None:
        data["origin"] = {"source": "engine", "kind": turn.ended_origin_kind}
    return data


async def end_turn(holder: Holder, turn: RunningTurn, *, usage: TokenUsage | None) -> None:
    """End the turn the holder runs (``write_turn_end``) and settle it, then wake the holder.

    From here the turn's events have ended: no stop step runs on it. Its state binding's updates apply first, over its
    value where it ended clean; a failed update writes its ``state_binding_failed`` error and the turn ends failed. A
    turn that answers to an address has its command done once what it owes the address is sent (``finish_answered``).
    The turn is settled whether its end succeeds or raises; what it raised fails the turn (``fail_turn``) and is
    raised.
    """
    held = holder.held
    turn.events_ended = True
    duration_ms = int((_now() - turn.started_at).total_seconds() * 1000)

    def read_end() -> TurnEnd:
        return _turn_end(turn, duration_ms, usage=usage)

    try:
        try:
            await end_turn_binding(
                held, turn, clean=turn.failed_by is None and not turn.stopped and turn.engine_gone_message is None
            )
        except InputBindingError as exc:
            await write_turn_failure(holder, turn, "state_binding_failed", error_text(exc))
        await write_turn_end(held, turn, read_end)
        if turn.address is not None:
            await finish_answered(holder, turn.command_id, finals_sent=turn.answered)
    except Exception as exc:
        fail_turn(holder, turn, exc)
        raise
    finally:
        held.turn = None
        turn.ended.set()
    holder.poke()


def _turn_end(turn: RunningTurn, duration_ms: int, *, usage: TokenUsage | None) -> TurnEnd:
    """The turn's end as its end write reads it.

    A turn the kind reported its engine's end during ends stopped for it, unless a door stopped it.
    """
    if turn.engine_gone_message is not None:
        stopped_at_engine_end(turn)
    error = None if turn.stopped else turn.failed_by
    return TurnEnd(
        number=turn.number,
        command_id=turn.command_id,
        run_id=turn.run_id,
        ended=turn_ended_data(turn, duration_ms),
        outcome="aborted" if turn.stopped else ("success" if error is None else "error"),
        error=error,
        asks_cause=turn.stop_cause if turn.stopped else ("stopped" if error is None else "failed"),
        usage=usage,
        done=turn.address is None,
    )


async def hold_input_turn(holder: Holder, number: int) -> ResolvedInput:
    """Hold the input's turn a lost holder left open, before the compute is read: the input its launch runs.

    Each final the turn wrote is sent again at the hold, whether the turn then goes on or ends. A turn gone on with is
    handed the input's text as recorded — the shaped one where its door shaped it — and no attachment and no line: its
    files and lines were placed at the turn's start, so nothing is resolved or placed in the inbox. Its end applies the
    updates of the binding recorded with the input, unless the log holds the turn failed.
    """
    held = holder.held
    row = await input_of_turn(held.session_id, number)
    if row is None:
        raise LookupError(f"session {held.session_id}: no input started turn {number}")
    command_id = await _taken_command_of(held.session_id, row.input_id)
    start = await turn_start(held.session_id, number)
    turn = RunningTurn(
        number=number,
        command_id=command_id,
        input_id=row.input_id,
        door=row.door,
        principal=start.account,
        key=row.key,
        run_id=turn_run_id(held.session_id, number),
        started_at=start.started_at,
        address=input_address(row),
        bound=row.bound,
        failed_by=await logged_failure(held.session_id, number),
    )
    await resend_resumed_finals(held, turn)
    held.turn = turn
    return ResolvedInput(turn=number, text=row.shaped.text if row.shaped is not None else row.text)


async def _taken_command_of(session_id: str, input_id: str) -> int:
    async with skeleton_reading(None) as conn:
        cursor = await conn.execute(
            "SELECT id FROM session_commands WHERE session_id = %s AND kind = 'input' AND payload ->> 'input_id' = %s",
            (session_id, input_id),
        )
        ((command_id,),) = await cursor.fetchall()
    return int(command_id)


async def execute_stop(holder: Holder, command: Command) -> None:
    """The ``stop`` command: taken and done, then the turn it names stopped where it still runs unstopped.

    A stop naming an input is the route's (:func:`execute_input_stop`).
    """
    if "input_id" in command.payload:
        await execute_input_stop(holder, command)
        return
    held = holder.held
    turn = held.turn
    async with held.fenced() as write:
        await write.take(command.id, held.token)
        await write.done(command.id)
    if turn is None or turn.number != command.payload.get("turn") or turn.stopped:
        return
    await stop_turn(holder, turn)


async def logged_bridge_result(holder: Holder, call_id: str) -> BridgeCallResult | None:
    """The result the log already holds for ``call_id``, if any; a failed one where it left the result out."""
    event = await bridge_result_of(holder.held.session_id, call_id)
    if event is None:
        return None
    if event.data["ok"] and "result" not in event.data:
        return unstored_result(call_id)
    return BridgeCallResult(
        ok=bool(event.data.get("ok")),
        result=event.data.get("result"),
        error=event.data.get("error"),
        cost_usd=event.data.get("cost_usd"),
    )


def bridge_for(
    holder: Holder, *, work_id: str | None, turn: int | None, asker: Callable[[int, str], SessionAsker]
) -> ToolBridge:
    """The bridge of the running turn, or of an open work under the bind of the turn that started it.

    ``asker`` gives the asker of a call by its turn and its ``call_id``.
    """
    held = holder.held
    running = held.turn
    if work_id is not None:
        number = held.record.open_work[work_id]
    elif running is not None:
        number = running.number
    else:
        number = turn or 0
    acting = ActingTurn(
        session_id=held.session_id,
        number=number,
        run_id=turn_run_id(held.session_id, number),
        template=held.record.agent,
        bind=lambda: turn_bind(holder, number),
        child_ended=holder.child_ended,
        in_flight=held.bridge_calls,
    )
    if running is not None and work_id is None:
        acting.stopped = lambda: running.stopped
    return SessionBridge(
        acting,
        logged_result=lambda call_id: logged_bridge_result(holder, call_id),
        write_event=bridge_event_writer(holder, number, work_id),
        write_end=bridge_end_writer(holder, number, work_id),
        asker=lambda call_id: asker(number, call_id),
        work_id=work_id,
    )


def bridge_event_writer(holder: Holder, number: int, work_id: str | None) -> BridgeEventWriter:
    """The writer of a bridge call's events under turn ``number``, fenced by the holder's lease.

    Each event is stamped with the open work ``work_id`` the call acts for, where it is one's.
    """
    held = holder.held

    async def write_event(event: str, data: dict[str, Any]) -> None:
        async with held.fenced() as write:
            await write.append(held.session_id, number, event, data, work_id=work_id)

    return write_event


def bridge_end_writer(holder: Holder, number: int, work_id: str | None) -> BridgeEndWriter:
    """The writer of a bridge call's end under turn ``number``, fenced by the holder's lease.

    Its ``bridge.result``, stamped with the open work ``work_id`` where the call acts for one, and the entries it adds
    to the turn's row are one write.
    """
    held = holder.held
    run_id = turn_run_id(held.session_id, number)

    async def write_end(data: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        async with held.fenced() as write:
            await write.append(held.session_id, number, "bridge.result", data, work_id=work_id)
            await get_run_index_store().append_calls_in(write.conn, run_id, entries)

    return write_end


async def emit_for_work(holder: Holder, work_id: str, event: KindEvent) -> None:
    """Write one event of an open work, stamped with its turn and its id.

    An event of a work not open is the session's refusal.
    """
    held = holder.held
    turn = held.record.open_work.get(work_id)
    if turn is None:
        await write_error(holder.held, 0, "no_work", f"work {work_id} is not open")
        return
    refusal = event_refusal(held.kind.name, event)
    if refusal is not None:
        await write_error(holder.held, turn, "event_refused", refusal, work_id=work_id)
        return
    await write_kind_event(holder, turn, event, work_id=work_id)


__all__ = [
    "bridge_end_writer",
    "bridge_event_writer",
    "bridge_for",
    "credentials_for_turn",
    "dropping",
    "emit_for_work",
    "end_turn",
    "execute_input",
    "execute_stop",
    "fail_turn",
    "hold_input_turn",
    "launch_turn",
    "logged_bridge_result",
    "next_turn_number",
    "open_turn_row",
    "ready_for_turn",
    "turn_ended_data",
    "write_kind_event",
    "write_turn_failure",
]
