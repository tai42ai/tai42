"""A turn: the input's execution, the turn's events read to their end, the stop, an answer's hand-off, a work's acts.

An input runs only on a session that has not ended when its turn would start: the wake, the build,
the engine's start and the credentials' placement it needs come first, each of them dropping the
input where it fails, and the input is taken in the write of its ``turn.started``, where a kind's ``fail``
pending then is executed instead and drops it. Every event the kind yields is checked against the
vocabulary; a ``message.delta`` reaches the live stream alone.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from tai42_contract.agent_kinds import (
    AskAnswered,
    AskExpired,
    AskWithdrawn,
    BridgeCallResult,
    KindEvent,
    ResolvedInput,
    ToolBridge,
    kind_event_refusal,
)
from tai42_contract.monitoring import TokenUsage
from tai42_contract.sessions import SessionInput
from tai42_kit.sessions.credentials import CREDENTIAL_UNRESOLVED, CredentialUnresolvedError

from tai42_skeleton.authz.execution import rebuild_execution_identity
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor.bridge import (
    ActingTurn,
    BridgeEndWriter,
    BridgeEventWriter,
    SessionBridge,
    end_calls_of_turn,
)
from tai42_skeleton.sessions.actor.compute import StepFailedError, wake_compute
from tai42_skeleton.sessions.actor.engine import place_credentials, resolve_credentials
from tai42_skeleton.sessions.actor.engine import start_engine as start_engine_rule
from tai42_skeleton.sessions.actor.failure import (
    Ending,
    command_done,
    execute_pending_fail,
    fail_session,
    failed_code,
    failed_refusal,
    leave_unapplied,
    write_error,
)
from tai42_skeleton.sessions.actor.held import RunningTurn, TurnBind
from tai42_skeleton.sessions.actor.inbox import resolve_attachments
from tai42_skeleton.sessions.actor.started_turns import answer_started
from tai42_skeleton.sessions.actor.turn_binds import turn_bind
from tai42_skeleton.sessions.actor.turn_end import TurnEnd, reported_usage, write_turn_end
from tai42_skeleton.sessions.actor.workspace_build import build_workspace
from tai42_skeleton.sessions.ended import has_ended, state_read
from tai42_skeleton.sessions.inputs import InputRecord, input_of_turn, read_input
from tai42_skeleton.sessions.log import LoggedEvent, bridge_result_of
from tai42_skeleton.sessions.queue import Command
from tai42_skeleton.sessions.store import newest_event_seq, sessions_read
from tai42_skeleton.sessions.streams import publish_delta
from tai42_skeleton.sessions.tool_reach import compute_tool_reach, keep_tool_reach
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def dropping(holder: Holder, command: Command, row: InputRecord, cause: str) -> Ending:
    """The ending that drops the input: taken in the same write as its ``input.dropped``, then done."""

    async def ending(write: SessionWrite) -> None:
        await write.take(command.id, holder.held.token)
        await write.append(holder.held.session_id, 0, "input.dropped", {**row.echo(), "cause": cause})
        await write.done(command.id)

    return ending


async def _drop(holder: Holder, command: Command, row: InputRecord, cause: str) -> None:
    async with holder.held.fenced() as write:
        await dropping(holder, command, row, cause)(write)
    answer_started(command.id, None)


async def execute_input(holder: Holder, command: Command) -> None:
    """Run the input's turn, or drop it where the session ended or a step before its turn fails."""
    held = holder.held
    row = await read_input(command.payload["input_id"])
    record = await held.reread()
    if has_ended(record, _now()):
        await _drop(holder, command, row, "expired" if state_read(record, _now()) == "expired" else "closed")
        return
    key_identity = None
    if row.key is not None:
        key_identity = await rebuild_execution_identity(row.key)
        if key_identity is None:
            await _drop(holder, command, row, "key revoked")
            return
    identity = key_identity or await rebuild_execution_identity(record.owner)
    if identity is None:
        message = f"the owner {record.owner} of session {held.session_id} cannot be bound"
        async with held.fenced() as write:
            await write.take(command.id, held.token)
            await write.append(held.session_id, 0, "error", {"code": "owner_unbound", "message": message})
        await fail_session(held, "input_failed", message, command_done(command, held.token))
        answer_started(command.id, None)
        return
    drop_failed = dropping(holder, command, row, "failed")
    if not await ready_for_turn(holder, drop_failed):
        answer_started(command.id, None)
        return
    if await credentials_for_turn(holder, command, identity, drop_failed) is not None:
        answer_started(command.id, None)
        return
    await _start_turn(holder, command, row, identity)


async def credentials_for_turn(holder: Holder, command: Command, identity: Any, ending: Ending) -> str | None:
    """Resolve the kind's credentials fresh and have the kind place them; the refusal's text, or ``None``.

    A resolution that refuses leaves the command done with its ``error {code: "credential_unresolved"}``
    and the session as it is; a placement that fails on a session that has not ended fails it with ``ending``.
    """
    held = holder.held
    try:
        await resolve_credentials(held, identity)
    except CredentialUnresolvedError as exc:
        await leave_unapplied(held, command, CREDENTIAL_UNRESOLVED, str(exc))
        return str(exc)
    if not await place_credentials(held, holder.runtime, ending):
        return failed_refusal(await failed_code(held))
    return None


async def ready_for_turn(holder: Holder, ending: Ending) -> bool:
    """Wake the compute and build where needed, then bring the engine up; ``False`` where a step failed."""
    held = holder.held
    try:
        await wake_compute(held, failure_code="wake_failed")
        await build_workspace(holder, failure_code="wake_failed", previous_version=held.record.built_version)
    except StepFailedError as failure:
        await fail_session(held, failure.code, failure.message, ending)
        return False
    return await start_engine_rule(held, holder.runtime, ending)


async def _start_turn(holder: Holder, command: Command, row: InputRecord, identity: Any) -> None:
    held = holder.held
    reach = await compute_tool_reach(held.template.tools, identity)
    held.read_stop()
    async with held.fenced() as write:
        record = await held.reread(write)
        if has_ended(record, await write.now()):
            await dropping(holder, command, row, "expired")(write)
            answer_started(command.id, None)
            return
        if await execute_pending_fail(held, write, dropping(holder, command, row, "failed")):
            answer_started(command.id, None)
            return
        number = await next_turn_number(write, held.session_id)
        principal = identity.principal if identity.principal is not None else held.record.owner
        turn = RunningTurn(
            number=number,
            command_id=command.id,
            input_id=row.input_id,
            door=row.door,
            principal=principal,
            key=row.key,
            run_id=turn_run_id(held.session_id, number),
            started_at=_now(),
        )
        await open_turn_row(write, held.session_id, turn)
        await write.take(command.id, held.token)
        await write.set_input_turn(row.input_id, number)
        await write.append(held.session_id, number, "turn.started", {"input_id": row.input_id})
        await write.set(held.session_id, state="running", last_turn_at=await write.now())
        await keep_tool_reach(write, held.session_id, reach)
    await held.reread()
    held.turn_binds[number] = TurnBind(door=row.door, identity=identity, reach=reach)
    held.turn = turn
    answer_started(command.id, number)
    try:
        resolved = await resolve_attachments(held, number, SessionInput(text=row.text, attachments=row.attachments))
    except Exception as exc:
        await write_error(holder.held, number, "turn_failed", str(exc) or type(exc).__name__)
        await end_turn(holder, turn, usage=None, failed=True)
        return
    _launch_turn(holder, turn, resolved)


def _launch_turn(holder: Holder, turn: RunningTurn, resolved: ResolvedInput) -> None:
    """Run the input's turn on the kind in the turn's own task."""
    turn.task = asyncio.create_task(_run_turn(holder, turn, holder.held.kind.turn(holder.runtime, resolved)))


async def next_turn_number(write: SessionWrite, session_id: str) -> int:
    """The next turn number of the session: a number is never given twice."""
    cursor = await write.execute(
        "SELECT COALESCE(MAX(turn), 0) + 1 FROM session_events WHERE session_id = %s AND event = 'turn.started'",
        (session_id,),
    )
    (number,) = await cursor.fetchone()
    return int(number)


def turn_run_id(session_id: str, number: int) -> str:
    """The id of turn ``number``'s row in the runs index."""
    return f"turn-{session_id}-{number}"


async def open_turn_row(write: SessionWrite, session_id: str, turn: RunningTurn) -> None:
    """Open the turn's row on the runs index in ``write``, under the turn's door and principal."""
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
        session_id=session_id,
        turn=turn.number,
    )


async def _run_turn(holder: Holder, turn: RunningTurn, events: Any) -> None:
    """Read the turn's events on to their end, then end the turn; what either raises fails the turn (``fail_turn``)."""
    held = holder.held
    usage: TokenUsage | None = None
    failed = False
    try:
        try:
            async for event in events:
                refusal = kind_event_refusal(held.kind.name, event)
                if refusal is not None:
                    await write_error(holder.held, turn.number, "event_refused", refusal)
                    failed = True
                    break
                usage = await write_kind_event(holder, turn.number, event, work_id=None) or usage
        except Exception as exc:
            failed = True
            await write_error(holder.held, turn.number, "turn_failed", str(exc) or type(exc).__name__)
        finally:
            aclose = getattr(events, "aclose", None)
            if aclose is not None:
                await aclose()
        await end_turn(holder, turn, usage=usage, failed=failed)
    except Exception as exc:
        fail_turn(holder, turn, exc)


def fail_turn(holder: Holder, turn: RunningTurn, failure: Exception) -> None:
    """Record ``failure`` as the turn's and end the hold on it: the next holder finishes the turn from the log."""
    turn.failure = failure
    holder.stop_on(failure)


async def write_kind_event(holder: Holder, turn: int, event: KindEvent, *, work_id: str | None) -> TokenUsage | None:
    """Write one checked kind event of ``turn``, waking the holder where it ends an open work; its usage, if any."""
    held = holder.held
    data = event.data.model_dump(mode="json")
    if event.event == "message.delta":
        delta = LoggedEvent(held.session_id, None, turn, _now(), event.event, data, event.frame_id)
        await publish_delta(delta, await newest_event_seq(held.session_id))
        return None
    async with held.fenced() as write:
        record = await held.reread(write)
        await write.append(held.session_id, turn, event.event, data, event.frame_id)
        if event.event == "background.started":
            await write.set(held.session_id, open_work={**record.open_work, data["work_id"]: turn})
        elif event.event == "background.finished":
            remaining = {key: value for key, value in record.open_work.items() if key != data["work_id"]}
            await write.set(held.session_id, open_work=remaining, last_work_at=await write.now())
    await held.reread()
    if event.event == "background.finished":
        holder.poke()
    return reported_usage(data) if event.event == "usage" else None


async def end_turn(holder: Holder, turn: RunningTurn, *, usage: TokenUsage | None, failed: bool) -> None:
    """End the turn the holder runs (``write_turn_end``) and settle it, then wake the holder.

    The turn is settled whether the end's write succeeds or raises; what it raised fails the turn (``fail_turn``)
    and is raised.
    """
    held = holder.held
    duration_ms = int((_now() - turn.started_at).total_seconds() * 1000)
    try:
        await write_turn_end(
            held,
            TurnEnd(
                number=turn.number,
                command_id=turn.command_id,
                run_id=turn.run_id,
                ended={"stopped": turn.stopped, "duration_ms": duration_ms},
                outcome="aborted" if turn.stopped else ("error" if failed else "success"),
                usage=usage,
                connections=list(held.credential_record),
            ),
        )
    except Exception as exc:
        fail_turn(holder, turn, exc)
        raise
    finally:
        held.turn = None
        turn.ended.set()
    holder.poke()


async def resume_turn(holder: Holder, number: int) -> None:
    """Take up the input's turn the engine still runs after a lost holder: its events read on through ``turn``."""
    held = holder.held
    row = await input_of_turn(held.session_id, number)
    if row is None:
        raise LookupError(f"session {held.session_id}: no input started turn {number}")
    command_id = await _taken_command_of(held.session_id, row.input_id)
    turn = RunningTurn(
        number=number,
        command_id=command_id,
        input_id=row.input_id,
        door=row.door,
        principal=held.record.owner,
        key=row.key,
        run_id=turn_run_id(held.session_id, number),
        started_at=_now(),
    )
    held.turn = turn
    _launch_turn(holder, turn, ResolvedInput(text=row.text) if row.text is not None else ResolvedInput(text=""))


async def _taken_command_of(session_id: str, input_id: str) -> int:
    async with sessions_read() as conn:
        cursor = await conn.execute(
            "SELECT id FROM session_commands WHERE session_id = %s AND kind = 'input' AND payload ->> 'input_id' = %s",
            (session_id, input_id),
        )
        (command_id,) = await cursor.fetchone()
    return int(command_id)


async def execute_stop(holder: Holder, command: Command) -> None:
    """The ``stop`` command: taken and done, then the turn it names stopped where it still runs unstopped."""
    held = holder.held
    turn = held.turn
    async with held.fenced() as write:
        await write.take(command.id, held.token)
        await write.done(command.id)
    if turn is None or turn.number != command.payload.get("turn") or turn.stopped:
        return
    await stop_turn(holder, turn)


async def stop_turn(holder: Holder, turn: RunningTurn) -> None:
    """Stop ``turn`` as ``stop`` does: its bridge calls in flight ended, their ends written, then ``kind.interrupt``.

    A call's end the hold could not write raises here once every call has ended, as it reached the hold through the
    hold's child door. The wait is shielded from the holder's own cancel: that cancel ends the stop, never a call's end,
    and a call failing after it leaves no result of the wait unread.
    """
    turn.stopped = True
    calls = end_calls_of_turn(holder.held.bridge_calls, turn.number)
    ends = await asyncio.shield(asyncio.gather(*calls, return_exceptions=True))
    failure = next((end for end in ends if isinstance(end, BaseException)), None)
    if failure is not None:
        raise failure
    await holder.held.kind.interrupt(holder.runtime)


async def execute_answer(holder: Holder, command: Command) -> None:
    """Hand the ask's typed end to the kind, then mark the command done."""
    held = holder.held
    outcome_payload = command.payload["outcome"]
    outcome: AskAnswered | AskExpired | AskWithdrawn
    kind = outcome_payload["outcome"]
    if kind == "answered":
        outcome = AskAnswered.model_validate(outcome_payload)
    elif kind == "expired":
        outcome = AskExpired.model_validate(outcome_payload)
    else:
        outcome = AskWithdrawn.model_validate(outcome_payload)
    async with held.fenced() as write:
        await write.take(command.id, held.token)
    await held.kind.answer(holder.runtime, command.payload["ask_id"], outcome)
    async with held.fenced() as write:
        await write.done(command.id)


async def logged_bridge_result(holder: Holder, call_id: str) -> BridgeCallResult | None:
    """The result the log already holds for ``call_id``, if any."""
    event = await bridge_result_of(holder.held.session_id, call_id)
    if event is None:
        return None
    return BridgeCallResult(
        ok=bool(event.data.get("ok")),
        result=event.data.get("result"),
        error=event.data.get("error"),
        cost_usd=event.data.get("cost_usd"),
    )


def bridge_for(holder: Holder, *, work_id: str | None, turn: int | None) -> ToolBridge:
    """The bridge of the running turn, or of an open work under the bind of the turn that started it."""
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
        bind=lambda: turn_bind(holder, number),
        child_ended=holder.child_ended,
        in_flight=held.bridge_calls,
    )
    if running is not None and work_id is None:
        acting.stopped = lambda: running.stopped
    return SessionBridge(
        acting,
        logged_result=lambda call_id: logged_bridge_result(holder, call_id),
        write_event=bridge_event_writer(holder, number),
        write_end=bridge_end_writer(holder, number),
        work_id=work_id,
    )


def bridge_event_writer(holder: Holder, number: int) -> BridgeEventWriter:
    """The writer of a bridge call's events under turn ``number``, fenced by the holder's lease."""
    held = holder.held

    async def write_event(event: str, data: dict[str, Any]) -> None:
        async with held.fenced() as write:
            await write.append(held.session_id, number, event, data)

    return write_event


def bridge_end_writer(holder: Holder, number: int) -> BridgeEndWriter:
    """The writer of a bridge call's end under turn ``number``, fenced by the holder's lease.

    Its ``bridge.result`` and its entry on the turn's row are one write.
    """
    held = holder.held
    run_id = turn_run_id(held.session_id, number)

    async def write_end(data: dict[str, Any], entry: dict[str, Any]) -> None:
        async with held.fenced() as write:
            await write.append(held.session_id, number, "bridge.result", data)
            await get_run_index_store().append_call_in(write.conn, run_id, entry)

    return write_end


async def emit_for_work(holder: Holder, work_id: str, event: KindEvent) -> None:
    """Write one event of an open work, stamped with its turn; one of a work not open is the session's refusal."""
    held = holder.held
    turn = held.record.open_work.get(work_id)
    if turn is None:
        await write_error(holder.held, 0, "no_work", f"work {work_id} is not open")
        return
    refusal = kind_event_refusal(held.kind.name, event)
    if refusal is not None:
        await write_error(holder.held, turn, "event_refused", refusal)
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
    "execute_answer",
    "execute_input",
    "execute_stop",
    "fail_turn",
    "logged_bridge_result",
    "next_turn_number",
    "open_turn_row",
    "ready_for_turn",
    "resume_turn",
    "stop_turn",
    "turn_run_id",
    "write_kind_event",
]
