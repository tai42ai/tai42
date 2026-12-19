"""The resume of a paused model call: an answer buffered into its step, and the step driven once when the last lands.

The questions of one step resume it together: an answer before the last is held and the run stays paused. The last
answer's worker wins the step's drive lease, builds the loop again from the entry's fields, puts each answer in its
tool call's place and goes on from the thread's latest checkpoint. The run's end is returned to the platform, which
delivers it; where the run answers to a chain, its end re-enters the holder through the chain's delivery tool. A
resumer of another driver that waits inline and chains the run takes it over: the run that held it before is told so,
under the door's declaration kept with the pause.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.conversations import TurnSupersededError
from tai42_contract.interactions import (
    ChainedResume,
    ParkRunTakenDownError,
    ResumeBuffered,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    get_chained_resume,
    get_resume_continuation_tool,
    reset_chained_resume,
    set_chained_resume,
)
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_adoption import fire_terminal_chain, supersede_chain_notice
from tai42_kit.interactions.park_index import Barrier, BarrierNotFoundError, DriveLease, LeaseLostError

from tai42_skeleton.operations.model_call.errors import ThreadBusyError, ThreadDriveLostError
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL
from tai42_skeleton.operations.model_call.pause.errors import (
    PauseBarrierNotFoundError,
    PauseEntryNotFoundError,
    PauseInterruptNotPendingError,
)
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.persist import chain_from_entry, landing_from_entry
from tai42_skeleton.operations.model_call.pause.takedown import aborted_outcome, finish_minted_thread, write_member_ends
from tai42_skeleton.operations.model_call.prepare import LoopFields, build_loop_parts
from tai42_skeleton.operations.model_call.run import drive_call
from tai42_skeleton.operations.model_call.thread_lease import WaitBound, held_for_drive
from tai42_skeleton.operations.model_call.thread_store import CallThread
from tai42_skeleton.runs.recorded_values import error_text

logger = logging.getLogger(__name__)


def as_outcome(value: Any, *, raise_failed: bool) -> Any:
    """What a resume face returns: a :class:`RunFailed` raised as the terminal failure where ``raise_failed``."""
    if isinstance(value, RunFailed) and raise_failed:
        raise RunTerminalFailed(value.outcome, reply=value.reply)
    return value


async def resume_model_call(interaction_id: str, answer: Any) -> Any:
    """Buffer ``answer`` into its step and, at the last of the step's answers, drive it once; return the outcome.

    A step resolved before replays its record; a detached tombstone is ``None``; a step still waiting for an answer
    is :class:`ResumeBuffered`. An unknown question, a missing barrier and a lease another worker holds raise.
    """
    index = pause_index()
    entry = await index.read_entry(interaction_id)
    if entry is None:
        raise PauseEntryNotFoundError(interaction_id)
    if index.tombstone_kind(entry) != "live":
        record = await index.read_tombstone_resolution(entry)
        return None if record is None else record.value
    thread_key, step = entry["thread_key"], entry["superstep_id"]
    try:
        progress = await index.buffer(thread_key, step, interaction_id, answer)
    except KeyError as exc:
        raise PauseInterruptNotPendingError(interaction_id, entry["interrupt_id"]) from exc
    except BarrierNotFoundError as exc:
        raise PauseBarrierNotFoundError(thread_key, step) from exc
    if progress.remaining:
        return ResumeBuffered(remaining_ids=progress.remaining)
    return await _drive_step(entry)


@dataclass(frozen=True)
class _Resumed:
    result: Any = None
    failed: RunFailed | None = None
    aborted: bool = False
    cancelled: asyncio.CancelledError | None = None


async def _resume_map(barrier: Barrier) -> dict[str, dict[str, Any]]:
    """The step's answers grouped by the interrupt each targets."""
    index = pause_index()
    resume_map: dict[str, dict[str, Any]] = {}
    for member in barrier.expected:
        parked = await index.read_entry(member)
        if parked is None or index.tombstone_kind(parked) != "live":
            raise PauseEntryNotFoundError(member)
        resume_map.setdefault(parked["interrupt_id"], {})[member] = barrier.outputs[member]
    return resume_map


def _resumer_takeover(stored: ChainedResume | None) -> ChainedResume | None:
    """The routing of a resumer of another driver that chains the run inline, where it takes the call over."""
    ambient = get_chained_resume()
    if ambient is None or get_resume_continuation_tool() == MODEL_CALL_RESUME_TOOL:
        return None
    if stored is not None and ambient.chain_key == stored.chain_key:
        return None
    return ambient


async def tell_superseded_holder(routing: ChainedResume, entry: Mapping[str, Any]) -> None:
    """Tell the run that held the call before that a resumer took it over, under the door's declaration kept.

    The resumer waits for the call's end and never for that run's, so its own declaration is not in force for it.
    """
    tool, payload = supersede_chain_notice(routing)
    landing = landing_from_entry(entry)
    with declare_caller_ask_landing(landing), declare_holder_caller_ask_landing(landing):
        await tai42_app.tools.run_tool(tool, payload, continues_chain=routing.asked_by)


async def _run_resumed(entry: Mapping[str, Any], routing: ChainedResume | None, resume_map: dict[str, Any]) -> _Resumed:
    """Drive the step once; a raise of the resumed run is its failed end, but those that end no run here."""
    token = set_chained_resume(routing)
    try:
        parts = await build_loop_parts(LoopFields.model_validate(entry["call"]))
        thread = CallThread(
            provider=entry["provider"],
            stored_name=entry["stored_name"],
            given=None if entry["minted"] else entry["stored_name"],
        )
        async with held_for_drive(thread, WaitBound.from_now()):
            end = await drive_call(parts, thread, can_pause=True, resume=resume_map)
    except (LeaseLostError, ParkRunTakenDownError, ThreadBusyError, ThreadDriveLostError):
        raise
    except asyncio.CancelledError as exc:
        return _Resumed(failed=aborted_outcome(type(exc).__name__), aborted=True, cancelled=exc)
    except TurnSupersededError as exc:
        return _Resumed(failed=aborted_outcome(type(exc).__name__), aborted=True)
    except RunTerminalFailed as exc:
        return _Resumed(failed=RunFailed(outcome=exc.outcome, reply=exc.reply))
    except Exception as exc:
        logger.error("model call: the resumed run of %s raised; it ends failed", entry["thread_key"], exc_info=True)
        return _Resumed(
            failed=RunFailed(outcome={"status": "error", "error_type": type(exc).__name__, "error": error_text(exc)})
        )
    finally:
        reset_chained_resume(token)
    return _Resumed(result=end.pause if end.pause is not None else end.answer)


async def end_failed(
    lease: DriveLease,
    barrier: Barrier,
    failed: RunFailed,
    routing: ChainedResume | None,
    *,
    cause: str,
    entry: Mapping[str, Any],
    aborted: bool,
) -> Any:
    """End a step as a failed end under ``lease``: fired up the chain where it has one, else recorded and returned.

    Each member's place the thread still holds as a pause is written first: its answer, else withdrawn for ``cause``.
    ``entry`` is an entry of the step, by which a thread minted for the run is marked finished.
    """
    index = pause_index()
    if not await lease.holds():
        raise LeaseLostError(lease.thread_id, lease.step)
    await write_member_ends(lease.thread_id, barrier, cause)
    member_ids = list(barrier.expected)
    if routing is not None:
        outcome = await fire_terminal_chain(routing, failed)
        await index.finalize(lease, member_ids=member_ids, resolution="terminal", value=outcome)
        await finish_minted_thread(entry)
        return outcome
    await index.finalize(lease, member_ids=member_ids, resolution="aborted" if aborted else "terminal", value=failed)
    await finish_minted_thread(entry)
    return failed


async def _drive_step(entry: Mapping[str, Any]) -> Any:
    index = pause_index()
    thread_key, step = entry["thread_key"], entry["superstep_id"]
    async with index.claim(thread_key, step) as lease:
        barrier = await index.read_barrier(thread_key, step)
        if barrier is None:
            raise PauseBarrierNotFoundError(thread_key, step)
        members = list(barrier.expected)
        resume_map = await _resume_map(barrier)
        stored = chain_from_entry(entry)
        takeover = _resumer_takeover(stored)
        resumed = await _run_resumed(entry, takeover or stored, resume_map)
        terminal_routing = stored
        if takeover is not None:
            if stored is not None:
                await tell_superseded_holder(stored, entry)
            terminal_routing = None
        if resumed.failed is not None:
            ending = end_failed(
                lease,
                barrier,
                resumed.failed,
                terminal_routing,
                cause=failed_outcome_text(resumed.failed.outcome),
                entry=entry,
                aborted=resumed.aborted,
            )
            if resumed.cancelled is not None:
                await asyncio.shield(ending)
                raise resumed.cancelled
            outcome = await ending
            if terminal_routing is None:
                raise RunTerminalFailed(resumed.failed.outcome, reply=resumed.failed.reply)
            return outcome
        return await _end_resumed(lease, members, resumed.result, terminal_routing, stored, entry)


async def _end_resumed(
    lease: DriveLease,
    members: list[str],
    result: Any,
    terminal_routing: ChainedResume | None,
    stored: ChainedResume | None,
    entry: Mapping[str, Any],
) -> Any:
    """Record a resumed step's pause again or its end, firing the end along the chain the call holds."""
    index = pause_index()
    if not await lease.holds():
        raise LeaseLostError(lease.thread_id, lease.step)
    if isinstance(result, SuspendedInteraction):
        await index.finalize(lease, member_ids=members, resolution="suspended", value=result)
        return result
    if terminal_routing is not None:
        result = await fire_terminal_chain(terminal_routing, result)
    elif stored is not None:
        result = await tai42_app.interactions.settle_chained_terminal(stored.chain_key, result)
    await index.finalize(lease, member_ids=members, resolution="terminal", value=result)
    await finish_minted_thread(entry)
    return result


__all__ = ["as_outcome", "end_failed", "resume_model_call", "tell_superseded_holder"]
