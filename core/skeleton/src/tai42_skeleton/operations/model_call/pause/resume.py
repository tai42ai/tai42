"""The resume of a paused model call: an answer buffered into its step, and the step driven once when the last lands.

The questions of one step resume it together: an answer before the last is held and the run stays paused. The last
answer's worker wins the step's drive lease, builds the loop again from the entry's fields, puts each answer in its
tool call's place and goes on from the thread's latest checkpoint. The drive's end is recorded on its step, with the
chain it is owed along, before it is delivered: along that chain, into the holder through the chain's delivery tool,
or with none returned to the platform, which delivers it. A redelivery delivers the recorded end again. A resumer of
another driver that waits inline and chains the run takes it over: the run that held it before is told so, under the
door's declaration kept with the pause.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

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
    drive_is_redelivered,
    get_chained_resume,
    get_resume_continuation_tool,
    reset_chained_resume,
    set_chained_resume,
)
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_adoption import fire_terminal_chain, supersede_chain_notice
from tai42_kit.interactions.park_index import (
    Barrier,
    BarrierNotFoundError,
    DriveLease,
    LeaseLostError,
    ResolutionRecord,
)
from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

from tai42_skeleton.operations.model_call.errors import ThreadBusyError, ThreadDriveLostError
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL
from tai42_skeleton.operations.model_call.pause.drive import DrivePause
from tai42_skeleton.operations.model_call.pause.errors import (
    PauseBarrierNotFoundError,
    PauseEntryNotFoundError,
    PauseInterruptNotPendingError,
)
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.persist import chain_from_entry, landing_from_entry
from tai42_skeleton.operations.model_call.pause.takedown import (
    aborted_outcome,
    end_left,
    finish_minted_thread,
    write_member_ends,
)
from tai42_skeleton.operations.model_call.prepare import LoopFields, build_loop_parts
from tai42_skeleton.operations.model_call.run import drive_call
from tai42_skeleton.operations.model_call.thread_lease import WaitBound, held_for_drive
from tai42_skeleton.operations.model_call.thread_store import CallThread
from tai42_skeleton.runs.recorded_values import error_text

logger = logging.getLogger(__name__)


def raise_failed_end(end: Any) -> Any:
    """``end`` as a resume face returns it: a :class:`RunFailed` is raised as the terminal failure."""
    if isinstance(end, RunFailed):
        raise RunTerminalFailed(end.outcome, reply=end.reply)
    return end


def failed_end(failure: RunTerminalFailed) -> RunFailed:
    """The failed end ``failure`` raises, as a value: :func:`raise_failed_end`'s inverse."""
    return RunFailed(outcome=failure.outcome, reply=failure.reply)


async def resume_model_call(interaction_id: str, answer: Any) -> Any:
    """Buffer ``answer`` into its step and, at the last of the step's answers, drive it once; return the outcome.

    A step resolved before delivers its recorded end again; a detached tombstone is ``None``; a step still waiting
    for an answer is :class:`ResumeBuffered`; a failed end is a :class:`RunFailed`. An unknown question, a missing
    barrier and a lease another worker holds raise.
    """
    index = pause_index()
    entry = await index.read_entry(interaction_id)
    if entry is None:
        raise PauseEntryNotFoundError(interaction_id)
    if index.tombstone_kind(entry) != "live":
        record = await index.read_tombstone_resolution(entry)
        return None if record is None else await deliver_end(record)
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
    """How a drive ended its run: its answer, its pause again or its failure, and the cancel that tore it down.

    ``questions`` and ``pause`` are what the drive kept of its own, taken down with a failed or aborted end.
    """

    end: Any
    questions: Iterable[str] = ()
    pause: DrivePause = field(default_factory=DrivePause)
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

    The resumer waits for the call's end and never for that run's, so its own declaration is not in force for it, and
    the end that run comes to, an answer returned or a failure raised, reaches no resumer: it is dropped here. Any
    other raise goes on.
    """
    tool, payload = supersede_chain_notice(routing)
    landing = landing_from_entry(entry)
    with (
        declare_caller_ask_landing(landing),
        declare_holder_caller_ask_landing(landing),
        contextlib.suppress(RunTerminalFailed),
    ):
        await tai42_app.tools.run_tool(tool, payload, continues_chain=routing.asked_by)


#: The raises of a resume that leave its step standing for another: the drive that holds the step's lease, the run's
#: kill, or the next call on its thread, which ends the step once it holds the thread.
_LEFT_STANDING_FOR_ANOTHER: Final = (LeaseLostError, ParkRunTakenDownError, ThreadBusyError)


def _raised_end(exc: Exception) -> RunFailed:
    """The failed end of a resumed run that raised ``exc``."""
    return RunFailed(outcome={"status": "error", "error_type": type(exc).__name__, "error": error_text(exc)})


async def _run_resumed(entry: Mapping[str, Any], routing: ChainedResume | None, resume_map: dict[str, Any]) -> _Resumed:
    """Drive the step once; a raise of the resumed run is its failed end, but those that leave it standing."""
    token = set_chained_resume(routing)
    questions: Iterable[str] = ()
    pause = DrivePause()
    try:
        parts = await build_loop_parts(LoopFields.model_validate(entry["call"]))
        questions = parts.tools.questions
        thread = CallThread(
            provider=entry["provider"],
            stored_name=entry["stored_name"],
            given=None if entry["minted"] else entry["stored_name"],
        )
        async with held_for_drive(thread, WaitBound.from_now()):
            end = await drive_call(parts, thread, can_pause=True, pause=pause, resume=resume_map)
    except _LEFT_STANDING_FOR_ANOTHER:
        raise
    except ThreadDriveLostError as exc:
        # A later drive of the step makes the lost hold good; where the platform makes none, the run has failed.
        if drive_is_redelivered():
            raise
        return _Resumed(_raised_end(exc), questions, pause)
    except asyncio.CancelledError as exc:
        return _Resumed(aborted_outcome(type(exc).__name__), questions, pause, aborted=True, cancelled=exc)
    except TurnSupersededError as exc:
        return _Resumed(aborted_outcome(type(exc).__name__), questions, pause, aborted=True)
    except RunTerminalFailed as exc:
        return _Resumed(failed_end(exc), questions, pause)
    except Exception as exc:
        logger.error("model call: the resumed run of %s raised; it ends failed", entry["thread_key"], exc_info=True)
        return _Resumed(_raised_end(exc), questions, pause)
    finally:
        reset_chained_resume(token)
    return _Resumed(end.pause if end.pause is not None else end.answer)


async def record_end(
    lease: DriveLease,
    barrier: Barrier,
    end: Any,
    chain: ChainedResume | None,
    *,
    withdrawn_for: str | None,
    entry: Mapping[str, Any],
    aborted: bool,
    questions: Iterable[str] = (),
    pause: DrivePause | None = None,
) -> ResolutionRecord:
    """Record ``end`` as how the step ``lease`` holds ended, owed along ``chain``; the step stands no more.

    Where ``withdrawn_for`` is given, each member's place the thread still holds as a pause is written first: its
    answer, else withdrawn for that cause. What the run's drives left is then taken down once the end is recorded: what
    the thread holds marked beyond the step, and the ``questions`` and ``pause`` the last drive kept. An end that could
    not be recorded leaves all of it standing.

    ``entry`` is an entry of the step, by which a thread minted for the run is marked finished once the run has ended.
    """
    if not await lease.holds():
        raise LeaseLostError(lease.thread_id, lease.step)
    left = None
    if withdrawn_for is not None:
        left = await write_member_ends(lease.thread_id, barrier, withdrawn_for)
    suspended = isinstance(end, SuspendedInteraction)
    record = ResolutionRecord("suspended" if suspended else "aborted" if aborted else "terminal", end, chain)
    await pause_index().finalize(
        lease, member_ids=list(barrier.expected), resolution=record.resolution, value=record.value, chain=record.chain
    )
    if not suspended:
        await finish_minted_thread(entry)
    if left is not None:
        await end_left(questions, pause or DrivePause(), left)
    return record


async def deliver_end(record: ResolutionRecord) -> Any:
    """Deliver a recorded end: fired along its chain, the outermost run's outcome returned, else returned itself.

    A holder's failed end, which its delivery tool raises, is returned as a :class:`RunFailed`.
    """
    if record.chain is None:
        return record.value
    try:
        return await fire_terminal_chain(record.chain, record.value)
    except RunTerminalFailed as failure:
        return failed_end(failure)


async def _drive_step(entry: Mapping[str, Any]) -> Any:
    index = pause_index()
    thread_key, step = entry["thread_key"], entry["superstep_id"]
    async with index.claim(thread_key, step) as lease:
        barrier = await index.read_barrier(thread_key, step)
        if barrier is None:
            raise PauseBarrierNotFoundError(thread_key, step)
        resume_map = await _resume_map(barrier)
        stored = chain_from_entry(entry)
        takeover = _resumer_takeover(stored)
        resumed = await _run_resumed(entry, takeover or stored, resume_map)
        ending = _end_resumed(lease, barrier, resumed, entry, stored, taken_over=takeover is not None)
        if resumed.cancelled is not None:
            await asyncio.shield(ending)
            raise resumed.cancelled
        return await ending


async def _end_resumed(
    lease: DriveLease,
    barrier: Barrier,
    resumed: _Resumed,
    entry: Mapping[str, Any],
    stored: ChainedResume | None,
    *,
    taken_over: bool,
) -> Any:
    """Record the drive's end on its step, then deliver it: to the resumer that took the call over, else by its chain.

    An end handed to that resumer is settled as the chain it leaves would have settled it.
    """
    end = resumed.end
    suspended = isinstance(end, SuspendedInteraction)
    superseded = stored if taken_over else None
    if superseded is not None and not suspended:
        end = await tai42_app.interactions.settle_chained_terminal(superseded.chain_key, end)
    recording = record_end(
        lease,
        barrier,
        end,
        None if taken_over or suspended else stored,
        withdrawn_for=failed_outcome_text(resumed.end.outcome) if isinstance(resumed.end, RunFailed) else None,
        entry=entry,
        aborted=resumed.aborted,
        questions=resumed.questions,
        pause=resumed.pause,
    )
    record = await finish_through_cancellation(recording, what="recording the resumed run's end")
    if superseded is not None:
        await tell_superseded_holder(superseded, entry)
    return await deliver_end(record)


__all__ = ["deliver_end", "raise_failed_end", "record_end", "resume_model_call", "tell_superseded_holder"]
