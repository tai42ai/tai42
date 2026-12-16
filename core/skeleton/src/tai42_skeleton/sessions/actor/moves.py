"""The holder's acts that move a session without a turn: a wake, a version move and a rewind.

Each is checked again when executed: what no longer holds leaves it unapplied with its ``error``,
the version move's shape. A wake is the holder's alone, so two wakes never race one create.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import RewindResult

from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError, running_handle, sleep_compute, wake_compute
from tai42_skeleton.sessions.actor.endings import shutdown_engine_between_turns
from tai42_skeleton.sessions.actor.engine import engine_wanted_between_turns, start_engine
from tai42_skeleton.sessions.actor.engine_step import needing_engine
from tai42_skeleton.sessions.actor.failure import (
    Ending,
    command_done,
    command_unapplied,
    fail_session,
    kind_step,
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


async def execute_agent_version(holder: Holder, command: Command) -> None:
    """Move the session to the version the command names, the wake's shape with a new spec."""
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
    previous = record.agent_version
    held.template = target
    async with held.fenced() as write:
        await write.take(command.id, held.token)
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


async def _rewind(holder: Holder, turn: int, results: list[RewindResult]) -> None:
    """The kind's ``rewind`` to ``turn``, its result kept in ``results``."""
    results.append(await holder.held.kind.rewind(holder.runtime, turn))


def _rewound(command: Command, token: str, turn: int, result: RewindResult) -> Ending:
    """The ending of an applied rewind: its command taken, ``session.rewound``, done."""

    async def ending(write: SessionWrite) -> None:
        await write.take(command.id, token)
        await write.append(
            command.session_id, 0, "session.rewound", {"turn": turn, "files_restored": result.files_restored}
        )
        await write.done(command.id)

    return ending


async def execute_rewind(holder: Holder, command: Command) -> None:
    """Resume the session from before the turn the command names, the engine up for the kind's rewind.

    The whole execution, the kind's ``rewind`` in it, is the step needing the engine, ended by its ``session.rewound``
    write: the kind's report of its engine's end anywhere in it leaves the rewind unapplied, the command done. The
    kind's refusal is the command's ``error``; the kind's ``fail`` is the session's failure, the command done.
    """
    held = holder.held
    turn = int(command.payload["turn"])
    done = command_done(command, held.token)
    async with needing_engine(held, done) as step:
        ending = step.ending(done)
        refusal = await _rewind_refusal(holder, turn)
        if step.taken:
            return
        if refusal is not None:
            await step.end(held, command_unapplied(command, held.token, "rewind_refused", refusal))
            return
        try:
            await wake_compute(held, failure_code="wake_failed")
        except StepFailedError as failure:
            await fail_session(held, failure.code, failure.message, ending)
            return
        if not await start_engine(held, holder.runtime, ending):
            return
        results: list[RewindResult] = []
        rewind = _rewind(holder, turn, results)
        if not await kind_step(held, ending, rewind, refuses_as(held, "rewind_refused", ending)):
            return
        await step.end(held, _rewound(command, held.token, turn, results[0]))
    await held.reread()


__all__ = ["execute_agent_version", "execute_rewind", "execute_wake"]
