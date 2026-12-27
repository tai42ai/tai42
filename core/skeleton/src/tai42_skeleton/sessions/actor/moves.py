"""The holder's acts that move a session without a turn: a wake, a version move and a rewind.

Each is checked again when executed: what no longer holds leaves it unapplied with its ``error``,
the version move's shape. A wake is the holder's alone, so two wakes never race one create.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError, running_handle, sleep_compute, wake_compute
from tai42_skeleton.sessions.actor.endings import shutdown_engine_between_turns
from tai42_skeleton.sessions.actor.engine import engine_wanted_between_turns, start_engine
from tai42_skeleton.sessions.actor.engine_step import needing_engine
from tai42_skeleton.sessions.actor.failure import (
    command_done,
    command_unapplied,
    fail_session,
    kind_call,
    leave_unapplied,
    refuses_as,
)
from tai42_skeleton.sessions.actor.workspace_build import build_workspace
from tai42_skeleton.sessions.ended import ended_detail, has_ended, state_read
from tai42_skeleton.sessions.open_work import open_work_refusal
from tai42_skeleton.sessions.pinned_template import template_at
from tai42_skeleton.sessions.queue import Command
from tai42_skeleton.sessions.turn_points import turn_point_refusal
from tai42_skeleton.sessions.turn_runs import turn_runs_or_waits
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


#: Why a rewind is not applied where its engine ended before the kind's ``rewind`` was called.
ENGINE_ENDED_BEFORE_REWIND: Final = "engine ended before the rewind"

#: The member of a version move's payload that keeps the version the session stood on when the move began.
_MOVED_FROM: Final = "from"

_KEEP_MOVED_FROM_SQL: Final = (
    "UPDATE session_commands SET payload = payload || jsonb_build_object(%s::text, %s::int) WHERE id = %s"
)


def _now() -> datetime:
    return datetime.now(UTC)


async def execute_wake(holder: Holder, command: Command) -> None:
    """Bring the compute up for a files act; done in the same write as ``last_files_at``."""
    held = holder.held
    record = await held.reread()
    state = state_read(record, _now())
    if state in {"closing", "closed"}:
        await leave_unapplied(held, command, "wake_refused", ended_detail(record, _now()) or "")
        return
    try:
        woke = await wake_compute(held, failure_code="wake_failed")
    except StepFailedError as failure:
        if state == "expired":
            await leave_unapplied(held, command, failure.code, failure.message)
        else:
            await fail_session(held, failure.code, failure.message, command_done(command, held.token))
        return
    if woke and state != "expired" and engine_wanted_between_turns(held):
        await start_engine(held, holder.runtime, command_done(command, held.token))
    async with held.fenced() as write:
        await write.take(command.id, held.token)
        await write.set(held.session_id, last_files_at=await write.now())
        await write.done(command.id)


async def _keep_moved_from(write: SessionWrite, command: Command, version: int) -> None:
    await write.execute(_KEEP_MOVED_FROM_SQL, (_MOVED_FROM, version, command.id))


async def execute_agent_version(holder: Holder, command: Command) -> None:
    """Move the session to the version the command names, the wake's shape with a new spec.

    The write that sets the version keeps the former one with the command: a move run again finds its own version set
    on the record.
    """
    held = holder.held
    record = await held.reread()
    version = int(command.payload["version"])
    refusal = ended_detail(record, _now()) or open_work_refusal(record)
    if refusal is not None:
        await leave_unapplied(held, command, "agent_version_refused", refusal)
        return
    target = await template_at(record.agent, version)
    try:
        await check_build_sources(held, target)
    except StepFailedError as refused:
        await leave_unapplied(held, command, "agent_version_refused", refused.message)
        return
    if await running_handle(held):
        if not await shutdown_engine_between_turns(holder, command_done(command, held.token)):
            return
        await sleep_compute(held)
    previous = int(command.payload.get(_MOVED_FROM, record.agent_version))
    held.template = target
    async with held.fenced() as write:
        await write.take(command.id, held.token)
        await _keep_moved_from(write, command, previous)
        await write.set(held.session_id, agent_version=version)
    await held.reread()
    try:
        await wake_compute(held, failure_code="wake_failed")
        await build_workspace(holder, failure_code="wake_failed", built_from=held.record)
    except StepFailedError as failure:
        await fail_session(held, failure.code, failure.message, command_done(command, held.token))
        return
    async with held.fenced() as write:
        await write.append(held.session_id, 0, "session.agent_version", {"from": previous, "to": version})
        await write.done(command.id)
    await held.reread()
    if engine_wanted_between_turns(held):
        await start_engine(held, holder.runtime, command_done(command, held.token))


async def _rewind_refusal(holder: Holder, turn: int) -> str | None:
    """Why the rewind to ``turn`` no longer holds at its execution, or ``None`` where it does."""
    held = holder.held
    record = await held.reread()
    if has_ended(record, _now()):
        return ended_detail(record, _now())
    if turn_runs_or_waits(record):
        return "a turn is running"
    if record.open_work:
        return open_work_refusal(record)
    refusal = await turn_point_refusal(held.session_id, turn)
    return None if refusal is None else refusal.text


async def execute_rewind(holder: Holder, command: Command) -> None:
    """Resume the session from before the turn the command names, the engine up for the kind's rewind.

    The execution up to the entry of the kind's ``rewind`` call is the step needing the engine: the kind's report of
    its engine's end in it leaves the rewind unapplied with its ``rewind_refused`` error, the command done. From that
    entry the rewind is the kind's: a report beside or inside the call makes its write and ends nothing of it, and the
    member's return is read as returned, its result ``session.rewound`` with the command done, its refusal the
    command's ``error``; the kind's ``fail`` is the session's failure, the command done.
    """
    held = holder.held
    turn = int(command.payload["turn"])
    done = command_done(command, held.token)
    engine_ended = command_unapplied(command, held.token, "rewind_refused", ENGINE_ENDED_BEFORE_REWIND)
    async with needing_engine(held, engine_ended) as step:
        refusal = await _rewind_refusal(holder, turn)
        if step.taken:
            return
        if refusal is not None:
            await step.end(held, command_unapplied(command, held.token, "rewind_refused", refusal))
            return
        try:
            await wake_compute(held, failure_code="wake_failed")
        except StepFailedError as failure:
            await fail_session(held, failure.code, failure.message, step.ending(done))
            return
        if not await start_engine(held, holder.runtime, step.ending(done)):
            return
    # Nothing awaits between the step's end and the call's entry: a report lands in the step or beside the call.
    async with kind_call(held, done, refuses_as(held, command, "rewind_refused")) as call:
        result = await held.kind.rewind(holder.runtime, turn)
    if call.ended:
        return
    async with held.fenced() as write:
        await write.take(command.id, held.token)
        await write.append(
            held.session_id, 0, "session.rewound", {"turn": turn, "files_restored": result.files_restored}
        )
        await write.done(command.id)
    await held.reread()


__all__ = ["execute_agent_version", "execute_rewind", "execute_wake"]
