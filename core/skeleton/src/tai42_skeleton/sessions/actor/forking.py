"""The fork, executed by its source's holder: the new session's open under both holds, ended in one write on both.

The holder takes the fork-opened session's hold as a part of its own and fences every write of the
fork by both leases. The open runs on from the new record's facts — a ledger row says the create
happened, ``built_version`` unset that the copy runs again, ``session.opened`` unwritten that
``kind.fork`` and the engine's start run again — so a re-run after a lost holder finishes it. Every
end — ``session.opened`` here with ``session.forked`` on the source, or ``session.failed`` here with
the source's ``error`` under one code — is one write with the command done. Then this worker holds
the new session as an open's first holder does.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tai42_contract.sandbox import SandboxPutFileBoundError

from tai42_skeleton.operations.sessions.pinned_template import template_at
from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError, bring_compute_up, running_handle, wake_compute
from tai42_skeleton.sessions.actor.engine import engine_wanted_between_turns, start_engine
from tai42_skeleton.sessions.actor.failure import command_done, fail_session, nothing_more
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.opening import build_workspace, open_reach
from tai42_skeleton.sessions.ended import fork_refusal, state_read
from tai42_skeleton.sessions.log import read_events_after
from tai42_skeleton.sessions.queue import Command, take_forked_hold
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.tool_reach import keep_tool_reach
from tai42_skeleton.sessions.turn_points import turn_point_refusal

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

#: The path of the workspace's root on both handles, the copy's one ``get_file`` and ``put_file``.
_WORKSPACE_ROOT = "."


def _now() -> datetime:
    return datetime.now(UTC)


async def _take_forked(source: Holder, forked_id: str) -> HeldSession:
    """Take the fork-opened session's hold under the source's, waiting out a lost source holder's lease."""
    held = source.held
    while True:
        async with held.fenced() as write:
            taken = await take_forked_hold(write, forked_id, held.token)
        if taken:
            break
        await asyncio.sleep(sessions_settings().stream_block_seconds)
    record = await read_record(forked_id)
    if record is None:
        raise LookupError(f"session {forked_id} does not exist")
    held.partner_ids = (forked_id,)
    return HeldSession(
        session_id=forked_id,
        token=held.token,
        kind=held.kind,
        template=await template_at(record.agent, record.agent_version),
        record=record,
        held_under=held.session_id,
    )


async def _not_applied(source: Holder, turn: int | None) -> str | None:
    """Why the fork no longer holds at its execution: the source ended, its kind's state ended, its turn dropped."""
    record = await source.held.reread()
    refusal = fork_refusal(record, _now())
    if refusal is not None or turn is None:
        return refusal
    point = turn_point_refusal(await read_events_after(record.id, 0, limit=1_000_000), record.id, turn)
    return None if point is None else point.text


async def _source_up(source: Holder) -> None:
    """Wake the source's compute for the read where it is not up; its engine as the one rule says, none if expired."""
    held = source.held
    woke = await wake_compute(held, failure_code="fork_failed")
    engine_wanted = woke and state_read(held.record, _now()) != "expired" and engine_wanted_between_turns(held)
    if engine_wanted and not await start_engine(held, source.runtime, nothing_more):
        raise StepFailedError("fork_failed", f"session {held.session_id}'s engine did not start")


async def _copy_workspace(source: HeldSession, forked: HeldSession) -> None:
    """Copy the source's ``/workspace`` into the new one as one tar through the two handles."""
    if source.sandbox is None or forked.sandbox is None:
        raise StepFailedError("fork_failed", "the fork's two computes are not both up")
    try:
        tar_stream = await source.sandbox.get_file(_WORKSPACE_ROOT, directory=True)
        await forked.sandbox.put_file(_WORKSPACE_ROOT, tar_stream, directory=True)
    except SandboxPutFileBoundError as exc:
        raise StepFailedError(
            "fork_failed", f"the workspace exceeds TAI_SANDBOX_PUT_FILE_MAX_BYTES ({exc.limit})"
        ) from exc
    except Exception as exc:
        raise StepFailedError("fork_failed", str(exc) or type(exc).__name__) from exc


async def _open_forked(source: Holder, forked: Holder, turn: int | None) -> None:
    """The fork's open steps, each run where the new record's facts say it has not happened."""
    held = forked.held
    await _source_up(source)
    if not await running_handle(held):
        await check_build_sources(held, held.template)
        sandbox_session_id = await bring_compute_up(held, failure_code="fork_failed")
        async with held.fenced() as write:
            await write.set(held.session_id, sandbox_session_id=sandbox_session_id)
        await held.reread()
    if held.record.built_version is None:
        await _copy_workspace(source.held, held)
    await build_workspace(forked, failure_code="fork_failed", previous_version=source.held.record.built_version)
    if source.held.sandbox is None:
        raise StepFailedError("fork_failed", f"session {source.held.session_id} has no compute up")
    try:
        await held.kind.fork(forked.runtime, source.held.sandbox, turn)
    except Exception as exc:
        raise StepFailedError("fork_failed", str(exc) or type(exc).__name__) from exc


async def execute_fork(source: Holder, command: Command) -> None:
    """Open the session the command names from its point of this one, then hold it here."""
    from tai42_skeleton.sessions.actor.workers import forked_holder, serve_continued

    forked_id = str(command.payload["session"])
    turn = command.payload.get("turn")
    forked = forked_holder(await _take_forked(source, forked_id))
    try:
        await _run_fork(source, forked, command, turn if isinstance(turn, int) else None)
    finally:
        source.held.partner_ids = ()
        forked.held.held_under = None
    serve_continued(forked)


async def _run_fork(source: Holder, forked: Holder, command: Command, turn: int | None) -> None:
    held = forked.held
    done = command_done(command, source.held.token)
    refusal = await _not_applied(source, turn)
    if refusal is not None:
        await fail_session(held, "fork_refused", refusal, done)
        return
    try:
        await _open_forked(source, forked, turn)
    except StepFailedError as failure:
        await fail_session(held, failure.code, failure.message, done)
        return
    reach = await open_reach(held)
    if reach is None:
        await fail_session(held, "fork_failed", f"session {held.session_id}'s own identity cannot be bound", done)
        return
    if held.record.keep_running and not await start_engine(held, forked.runtime, done):
        return
    async with held.fenced() as write:
        await write.set(held.session_id, state="idle")
        opened = await held.reread(write)
        await write.append(held.session_id, 0, "session.opened", opened.model_dump(mode="json"))
        await keep_tool_reach(write, held.session_id, reach)
        await write.append(source.held.session_id, 0, "session.forked", {"session": held.session_id, "turn": turn})
        await done(write)
    await held.reread()


__all__ = ["execute_fork"]
