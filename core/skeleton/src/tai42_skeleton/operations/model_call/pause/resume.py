"""The resume of a paused model call: an answer buffered into its step, and the step driven once when the last lands.

The questions of one step resume it together: an answer before the last is held and the run stays paused. The last
answer's worker wins the step's drive lease, builds the loop again from the entry's fields, puts each answer in its
tool call's place and goes on from the thread's latest checkpoint, under no run's chain routing. The drive's end is
recorded on its step, then delivered by the kit to every run that waits for it
(:func:`tai42_kit.interactions.park_wait.deliver_end`); a redelivery delivers what is left of it. A drive that pauses
again writes its new step over the one it resumed, which hands it its waiters.

A run that answers with a chain routing bound waits for the step: it is written as one of its waiters with its answer.
The end is shaped by the output stages the call was dispatched through, whoever waits for it, once: where it is
recorded.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from tai42_contract.conversations import TurnSupersededError
from tai42_contract.interactions import (
    ParkRunTakenDownError,
    ResumeBuffered,
    RunFailed,
    RunTerminalFailed,
    drive_is_redelivered,
)
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_index import (
    Barrier,
    BarrierNotFoundError,
    BufferResult,
    DriveLease,
    LeaseLostError,
    ResolutionRecord,
    StepAlreadyResolvedError,
)
from tai42_kit.interactions.park_nesting import nested_in_step
from tai42_kit.interactions.park_wait import buffer_answer, deliver_end, held_landing, raised_failure
from tai42_kit.interactions.park_waited import open_questions_behind
from tai42_kit.utils.error_text import error_text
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
from tai42_skeleton.operations.model_call.pause.own_end import as_its_own_run, settled_end
from tai42_skeleton.operations.model_call.pause.takedown import (
    aborted_outcome,
    end_left,
    finish_minted_thread,
    write_member_ends,
)
from tai42_skeleton.operations.model_call.prepare import LoopFields, build_loop_parts
from tai42_skeleton.operations.model_call.run import drive_call
from tai42_skeleton.operations.model_call.thread_lease import WaitBound, held_for_drive
from tai42_skeleton.operations.model_call.thread_store import CallThread, drive_retention, end_retention
from tai42_skeleton.presets.secret_refs import put_back_secrets

logger = logging.getLogger(__name__)


def raise_failed_end(end: Any) -> Any:
    """``end`` as a resume face returns it: a :class:`RunFailed` is raised as the terminal failure."""
    if isinstance(end, RunFailed):
        raise raised_failure(end)
    return end


async def resume_model_call(interaction_id: str, answer: Any) -> Any:
    """Buffer ``answer`` into its step and, at the last of the step's answers, drive it once; return the outcome.

    The run waiting under the chain routing bound now is written as a waiter of the step with the answer. A step
    resolved before, or by another drive meanwhile, delivers what is left of its recorded end; a detached tombstone is
    ``None``; a step still waiting for an answer is :class:`ResumeBuffered`, with the open questions behind the step,
    its own and those of the runs it waits for, and their latest deadline; a failed end is a :class:`RunFailed`.

    A failed fire raises as it is, and so do an end that could not be settled or recorded, the write of a pause over
    the step, the growth of its waiters after it, and a thread hold lost or a cancel before the run began where the
    platform delivers the answer again. The platform then delivers the answer again, which tells the end recorded,
    drives the step where no drive of it began, and ends the run failed where one did. Any other failure is the run's
    failed end at once, with its text.

    Raises:
        PauseEntryNotFoundError: No pause holds the question, or another question of its step.
        PauseInterruptNotPendingError: The step does not wait for the question.
        PauseBarrierNotFoundError: The step's barrier is gone, and no end of the step is recorded.
        WaiterNotParkedError: A run waiting for the step's end has not parked yet.
        ResolutionMissingError: The step ended and its recorded end is gone.
        ParkIndexCorruptError: What the index stores of the step does not read.
        MemberAnsweredError: The question was answered before, with another answer.
        DriveInProgressError: Another worker drives the step.
        LeaseLostError: Another worker took the step while it was driven.
        BarrierFieldsUnreadError: A field was written onto the step's barrier while it was driven.
        ThreadBusyError: The call's thread stayed busy past the bound; the step stands.
        ThreadDriveLostError: The drive lost its thread before the run began, and the platform redelivers the answer,
            or as its pause was written.
        ParkRunTakenDownError: The run was taken down while it was driven.
        WaitCycleError: The run waiting under the chain routing is nested in a call the step waits for; its answer is
            not written.
    """
    index = pause_index()
    entry = await index.read_entry(interaction_id)
    if entry is None:
        raise PauseEntryNotFoundError(interaction_id)
    if index.tombstone_kind(entry) != "live":
        return await _deliver_recorded(await index.read_tombstone_resolution(entry))
    thread_key, step = entry["thread_key"], entry["superstep_id"]
    try:
        progress = await buffer_answer(index, thread_key, step, interaction_id, answer)
    except KeyError as exc:
        raise PauseInterruptNotPendingError(interaction_id, entry["interrupt_id"]) from exc
    except (BarrierNotFoundError, StepAlreadyResolvedError):
        progress = None
    if progress is None:
        return await _deliver_recorded(await _recorded_meanwhile(interaction_id, thread_key, step))
    if progress.remaining:
        return await _still_waiting(thread_key, step, progress)
    return await _drive_step(interaction_id, entry)


async def _recorded_meanwhile(interaction_id: str, thread_key: str, step: str) -> ResolutionRecord | None:
    """The end another drive recorded for the step of ``interaction_id``, whose barrier went since its entry was read.

    ``None`` where the question's entry is a detached tombstone.

    Raises:
        PauseBarrierNotFoundError: No drive ended the step.
    """
    index = pause_index()
    entry = await index.read_entry(interaction_id)
    if entry is None or index.tombstone_kind(entry) == "live":
        raise PauseBarrierNotFoundError(thread_key, step)
    return await index.read_tombstone_resolution(entry)


async def _deliver_recorded(record: ResolutionRecord | None) -> Any:
    """Deliver what is left of the end ``record`` holds; ``None`` for no record, which a detached tombstone has."""
    return None if record is None else await deliver_end(pause_index(), record)


async def _still_waiting(thread_key: str, step: str, progress: BufferResult) -> ResumeBuffered:
    """The step's wait on what is left: the open questions behind it, with their latest deadline.

    None is open where each call left has its run driven now: the step still waits, till its own latest deadline.
    """
    behind = await open_questions_behind(pause_index(), thread_key, step)
    return ResumeBuffered(
        remaining_ids=list(behind.ids),
        resume_owner=MODEL_CALL_RESUME_TOOL,
        expiry_at=behind.deadline if behind.ids else progress.latest_deadline(progress.remaining),
    )


@dataclass(frozen=True)
class _Resumed:
    """How a drive ended its run: its answer, its pause again or its failure, and the cancel that tore it down.

    ``questions`` and ``pause`` are what the drive kept of its own, taken down with a failed or aborted end.
    """

    end: Any
    pause: DrivePause
    questions: Iterable[str] = ()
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


#: The raises of a resume that leave its step standing for another: the drive that holds the step's lease, the run's
#: kill, or the next call on its thread, which ends the step once it holds the thread.
_LEFT_STANDING_FOR_ANOTHER: Final = (LeaseLostError, ParkRunTakenDownError, ThreadBusyError)


def _raised_end(exc: Exception) -> RunFailed:
    """The failed end of a resumed run that raised ``exc``."""
    return RunFailed(outcome={"status": "error", "error_type": type(exc).__name__, "error": error_text(exc)})


async def _run_resumed(
    entry: Mapping[str, Any], lease: DriveLease, barrier: Barrier, resume_map: dict[str, Any]
) -> _Resumed:
    """Drive the step of ``barrier``, held by ``lease``, once, under its holder's caller-ask landing.

    A pause of the drive is written over the step resumed.

    A raise of the resumed run is its failed end, but those that leave the step standing
    (``_LEFT_STANDING_FOR_ANOTHER``), the write of its next pause over it, and a thread hold lost or a cancel before
    the run began where the platform delivers the answer again.
    """
    pause = DrivePause(resumed=(lease, barrier))
    questions: Iterable[str] = ()
    try:
        fields = LoopFields.model_validate(put_back_secrets(entry["call"], entry["secrets"]))
        parts = await build_loop_parts(fields)
        questions = parts.tools.questions
        thread = CallThread(
            provider=entry["provider"],
            stored_name=entry["stored_name"],
            given=None if entry["minted"] else entry["stored_name"],
            retention=drive_retention(fields.thread_retention),
        )
        async with held_for_drive(thread, WaitBound.from_now()):
            with held_landing(barrier), as_its_own_run(entry):
                end = await drive_call(
                    parts,
                    thread,
                    can_pause=True,
                    pause=pause,
                    dispatched_under=entry["dispatched_under"],
                    resume=resume_map,
                    requests_made=entry["requests_made"],
                )
    except _LEFT_STANDING_FOR_ANOTHER:
        raise
    except ThreadDriveLostError as exc:
        # A later drive of the step makes the lost hold good; where none is made, the run has failed.
        if pause.replacing or (drive_is_redelivered() and not lease.begun):
            raise
        return _Resumed(_raised_end(exc), pause, questions)
    except asyncio.CancelledError as exc:
        if pause.replacing or (drive_is_redelivered() and not lease.begun):
            raise
        return _Resumed(aborted_outcome(type(exc).__name__), pause, questions, aborted=True, cancelled=exc)
    except TurnSupersededError as exc:
        return _Resumed(aborted_outcome(type(exc).__name__), pause, questions, aborted=True)
    except RunTerminalFailed as exc:
        return _Resumed(RunFailed(outcome=exc.outcome, reply=exc.reply), pause, questions)
    except Exception as exc:
        if pause.replacing:
            raise
        logger.error("model call: the resumed run of %s raised; it ends failed", entry["thread_key"], exc_info=True)
        return _Resumed(_raised_end(exc), pause, questions)
    return _Resumed(end.pause if end.pause is not None else end.answer, pause)


async def _record_end(
    lease: DriveLease, barrier: Barrier, entry: Mapping[str, Any], resumed: _Resumed
) -> ResolutionRecord:
    """Record how the drive ended the step ``lease`` holds; the step stands no more.

    A failed end writes each member's place the thread still holds as a pause first: its answer, else withdrawn for
    that failure. What the run's drives left is taken down once the end is recorded: what the thread holds marked
    beyond the step, and the questions and pause the last drive kept. An end that could not be recorded leaves all of
    it standing. A thread minted for the run is marked finished once the run has ended.
    """
    end = await settled_end(entry, barrier, resumed.end)
    if not await lease.holds():
        raise LeaseLostError(lease.thread_id, lease.step)
    left, retention = None, end_retention(entry)
    if isinstance(resumed.end, RunFailed):
        left = await write_member_ends(lease.thread_id, barrier, failed_outcome_text(resumed.end.outcome), retention)
    record = await pause_index().finalize(
        lease,
        member_ids=list(barrier.expected),
        resolution="aborted" if resumed.aborted else "terminal",
        value=end,
        fields_read=barrier.fields_read(),
    )
    await finish_minted_thread(entry, retention)
    if left is not None:
        await end_left(resumed.questions, resumed.pause, left)
    return record


async def _drive_step(interaction_id: str, entry: Mapping[str, Any]) -> Any:
    """Drive the step of ``entry`` under its lease, record its end, then deliver it to every run waiting for it.

    A step another drive ended before the lease was won is not driven: the end recorded is delivered.
    """
    index = pause_index()
    thread_key, step = entry["thread_key"], entry["superstep_id"]
    async with index.claim(thread_key, step) as lease:
        barrier = await index.read_barrier(thread_key, step)
        if barrier is None:
            record = await _recorded_meanwhile(interaction_id, thread_key, step)
        else:
            resume_map = await _resume_map(barrier)
            async with nested_in_step(index, thread_key, step):
                resumed = await _run_resumed(entry, lease, barrier, resume_map)
            if resumed.pause.replacing:
                return resumed.end
            record = await finish_through_cancellation(
                _record_end(lease, barrier, entry, resumed), what="recording the resumed run's end"
            )
            if resumed.cancelled is not None:
                raise resumed.cancelled
    return await _deliver_recorded(record)


__all__ = ["raise_failed_end", "resume_model_call"]
