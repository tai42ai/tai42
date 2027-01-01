"""Ending one paused step of one run without resuming it: its thread written, and the step's end.

Before a step is ended, each member's tool call place in the thread is written with the answer the step buffered for
it, as the resume would have put it, else ``withdrawn: <cause>``; so no thread keeps a pause marker after a takedown.
A thread that no longer holds the step is written nothing, and the step is ended all the same. A kill and a give-up of
the step, a later call on the thread and a drive that left its own step end a step through this one module.

What the thread's latest step holds marked beyond the members is what a lost drive of the run left: it is read with the
members' places and taken down beside what a drive that raised kept of its own: once the step's end is recorded where
this module records it, before where the kit records it after the driver's act. A later call that ends the pauses a
thread was left with takes down what they marked by the same rule.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from langchain_core.messages import BaseMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
from langgraph.graph import START, MessagesState, StateGraph
from tai42_contract.interactions import RunFailed
from tai42_kit.interactions.park_adoption import is_chained_park_key
from tai42_kit.interactions.park_index import Barrier, DriveInProgressError, DriveLease
from tai42_kit.interactions.park_wait import leave_waited_runs
from tai42_kit.llm.checkpoint.retention import ThreadRetention
from tai42_kit.llm.thread_write import write_thread_messages

from tai42_skeleton.interactions.kill import abort_parked_step
from tai42_skeleton.interactions.parked_runs import withdraw_left_question
from tai42_skeleton.operations.model_call.names import split_thread_key
from tai42_skeleton.operations.model_call.pause.drive import DrivePause, PausedStep, detach_claims
from tai42_skeleton.operations.model_call.pause.errors import PauseBarrierNotFoundError, PausedStepUnheldError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import answered_message, paused_slots, run_markers
from tai42_skeleton.operations.model_call.thread_lease import held_for_takedown
from tai42_skeleton.operations.model_call.thread_store import (
    CallThread,
    end_retention,
    mark_minted_thread_finished,
    thread_saver,
)

logger = logging.getLogger(__name__)

#: The cause a step is ended with where its drive indexed it and ended without handing its pause over.
LEFT_STEP_CAUSE: Final = "the model call ended before its pause was handed over"


@dataclass(frozen=True)
class ThreadLeft:
    """What a thread's latest step holds marked beyond the members of the step being ended.

    ``questions`` are the questions asked, ``claims`` each chained call no step waits on with the nested run's deadline,
    and ``steps`` the thread's other steps the pause index still holds live.
    """

    questions: list[str] = field(default_factory=list)
    claims: dict[str, datetime | None] = field(default_factory=dict)
    steps: list[PausedStep] = field(default_factory=list)


def aborted_outcome(cause: str) -> RunFailed:
    """The failed end of a run taken down, its cause named."""
    return RunFailed(outcome={"status": "aborted", "reason": cause})


def _writes_nothing(state: MessagesState) -> dict[str, Any]:  # noqa: ARG001 - langgraph's node protocol names the parameter
    return {}


async def _left_on_thread(thread_key: str, held: CheckpointTuple, members: Iterable[str]) -> ThreadLeft:
    """What the latest step of ``held``, committed or pending, marks beyond ``members``.

    A marker naming a question another thread's step waits on is that run's, and is passed over.
    """
    index = pause_index()
    written: list[Sequence[BaseMessage]] = [held.checkpoint["channel_values"].get("messages", [])]
    written += [value for _task, channel, value in held.pending_writes or [] if channel == "messages"]
    left = ThreadLeft()
    for marker in [marker for messages in written for marker in run_markers(messages)]:
        if marker.key in members:
            continue
        entry = await index.read_entry(marker.key)
        if entry is not None and index.tombstone_kind(entry) == "live":
            if entry["thread_key"] != thread_key:
                continue
            left.steps.append(PausedStep(thread_key, entry["superstep_id"]))
        if not is_chained_park_key(marker.key):
            left.questions.extend(marker.questions)
        elif entry is None:
            left.claims[marker.key] = marker.deadline
    return left


async def live_entry(barrier: Barrier) -> dict[str, Any] | None:
    """The entry of the first member of ``barrier`` the index still holds live, ``None`` where it holds none.

    What a step's entries say of its thread and its run is the same for each.
    """
    index = pause_index()
    for member in barrier.expected:
        entry = await index.read_entry(member)
        if entry is not None and index.tombstone_kind(entry) == "live":
            return entry
    return None


async def _latest(
    thread_key: str, retention: ThreadRetention | None = None
) -> tuple[BaseCheckpointSaver[Any], Any, CheckpointTuple | None]:
    """The saver of the thread ``thread_key`` names, its config and its latest checkpoint, else ``None``.

    What the saver writes is kept by ``retention``, the installation's for ``None``.
    """
    provider, stored_name = split_thread_key(thread_key)
    saver = await thread_saver(provider, retention)
    config: Any = {"configurable": {"thread_id": stored_name}}
    return saver, config, await saver.aget_tuple(config)


async def thread_left(thread_key: str) -> ThreadLeft:
    """What the thread's latest step holds marked, for a call that holds the thread and ends those pauses itself."""
    _saver, _config, held = await _latest(thread_key)
    return ThreadLeft() if held is None else await _left_on_thread(thread_key, held, ())


async def write_member_ends(
    thread_key: str, barrier: Barrier, cause: str, retention: ThreadRetention | None
) -> ThreadLeft:
    """Write each member's place in the step's thread: its buffered answer, else ``withdrawn: <cause>``.

    The thread is held from the read to the write, the step's own lease held before it. A thread whose store holds no
    checkpoint is written nothing; a member whose place the thread no longer holds as a pause is passed over. The write
    is kept by ``retention``, the installation's for ``None``. Returns what the thread held marked beyond the members,
    for :func:`end_left`.
    """
    provider, stored_name = split_thread_key(thread_key)
    async with held_for_takedown(CallThread(provider=provider, stored_name=stored_name, given=stored_name)):
        saver, config, held = await _latest(thread_key, retention)
        if held is None:
            logger.info("model call: thread %s no longer holds its paused step; nothing is written", thread_key)
            return ThreadLeft()
        left = await _left_on_thread(thread_key, held, barrier.expected)
        slots = paused_slots(held.checkpoint["channel_values"].get("messages", []))
        messages: list[ToolMessage] = [
            answered_message(slots[member], barrier.outputs.get(member, f"withdrawn: {cause}"))
            for member in barrier.expected
            if member in slots
        ]
        if messages:
            graph = StateGraph(MessagesState)
            graph.add_node("written", _writes_nothing)
            graph.add_edge(START, "written")
            await write_thread_messages(graph.compile(checkpointer=saver), config, messages)
    return left


async def _withdraw(questions: Iterable[str]) -> None:
    """Withdraw each question; a failed withdrawal is logged as an error and the end it follows stands.

    That end is landed before, so no step waits on the question any more, which stays asked until its own deadline. A
    question already answered stays answered; one the store no longer holds is passed over.
    """
    for interaction_id in questions:
        try:
            await withdraw_left_question(interaction_id)
        except Exception:
            logger.error(
                "model call: question %s its drive stored and did not pause on could not be withdrawn",
                interaction_id,
                exc_info=True,
            )


async def _end_left_step(paused: PausedStep) -> None:
    """End the step a drive indexed and left; one never indexed, ended or held by another is passed over.

    The step's lease holder ends a step held by another. One beside which a run it alone waited on is driven, that
    drive asked to stop, is handed to the platform's step abort, whose kill-due record ends it once that drive parks
    again or lets go. Any other failure is logged as an error and the end it follows stands: that end is landed before,
    and the step stays indexed, ended by the next call on a named thread; on a thread minted for the run no call
    comes, and it stands until its index entries lapse.
    """
    try:
        driven = await _abort_left_step(paused)
        if driven is not None:
            await _abort_by_the_platform(paused, driven)
    except PauseBarrierNotFoundError:
        return
    except Exception:
        logger.error(
            "model call: step %s of %s its drive indexed and left could not be ended",
            paused.step,
            paused.thread_key,
            exc_info=True,
        )


async def _abort_left_step(paused: PausedStep) -> Barrier | None:
    """Abort the step under its lease; its barrier where a run it alone waited on is driven, else ``None``."""
    index = pause_index()
    barrier = await index.read_barrier(paused.thread_key, paused.step)
    if barrier is None:
        return None
    lease = index.claim(paused.thread_key, paused.step)
    try:
        await lease.acquire()
    except DriveInProgressError:
        return None
    try:
        await abort_step(lease, LEFT_STEP_CAUSE)
    except DriveInProgressError:
        return barrier
    finally:
        await lease.close()
    return None


async def _abort_by_the_platform(paused: PausedStep, barrier: Barrier) -> None:
    """Abort the step of ``barrier`` through the platform by the first of its members the platform still holds.

    Raises:
        PausedStepUnheldError: The platform holds none of the step's members.
    """
    for member in barrier.expected:
        if await abort_parked_step(member, reason=LEFT_STEP_CAUSE):
            return
    raise PausedStepUnheldError(paused.thread_key, paused.step)


async def end_left(questions: Iterable[str], pause: DrivePause, thread: ThreadLeft) -> None:
    """Take down what the drives of a run that ended left: what the last one kept, and what its thread holds marked.

    The questions stored are withdrawn, the steps indexed ended, then the chained calls claimed detached: a call an
    indexed step paused on keeps the platform's door of its run until that step's end is carried.
    """
    await _withdraw(dict.fromkeys([*questions, *thread.questions]))
    indexed = [pause.step] if pause.step is not None else []
    for paused in dict.fromkeys([*indexed, *thread.steps]):
        await _end_left_step(paused)
    await detach_claims({**thread.claims, **pause.claims})


async def finish_minted_thread(entry: Mapping[str, Any], retention: ThreadRetention | None) -> None:
    """Mark the thread of ``entry`` finished by ``retention`` where it was minted for the run, which has ended."""
    if entry["minted"]:
        await mark_minted_thread_finished(entry["provider"], entry["stored_name"], retention)


async def end_step(lease: DriveLease, barrier: Barrier, cause: str, *, entry: Mapping[str, Any]) -> RunFailed:
    """End the one step ``lease`` holds as a takedown, its end left to its caller to record; return that end.

    Its thread is written, the thread minted for the run marked finished, and what the thread held marked beyond the
    step taken down. ``entry`` is an entry of the step.
    """
    retention = end_retention(entry)
    left = await write_member_ends(lease.thread_id, barrier, cause, retention)
    await finish_minted_thread(entry, retention)
    await end_left((), DrivePause(), left)
    return aborted_outcome(cause)


async def abort_step(lease: DriveLease, cause: str) -> None:
    """End the one step ``lease`` holds as a takedown, with no run told: its thread written, the step aborted.

    The step first leaves the runs it waits on, as every step the kit ends does; a run left with nobody waiting on it
    ends. What its thread held marked beyond the step is taken down after. The thread is written by the retention the
    step's entry declares, the installation's where no entry is left. It is not marked finished: whoever ended the run
    marks a thread minted for it.

    Raises:
        PauseBarrierNotFoundError: The step's barrier is gone.
        DriveInProgressError: Another worker drives a run the step alone waited on, and that one's driver was asked to
            stop; the step stands.
    """
    index = pause_index()
    barrier = await index.read_barrier(lease.thread_id, lease.step)
    if barrier is None:
        raise PauseBarrierNotFoundError(lease.thread_id, lease.step)
    entry = await live_entry(barrier)
    await leave_waited_runs(index, lease.thread_id, lease.step, barrier, cause)
    retention = None if entry is None else end_retention(entry)
    left = await write_member_ends(lease.thread_id, barrier, cause, retention)
    ended = aborted_outcome(cause)
    await index.finalize(
        lease,
        member_ids=list(barrier.expected),
        resolution="aborted",
        value=ended,
        fields_read=barrier.fields_read(),
    )
    await end_left((), DrivePause(), left)


__all__ = [
    "LEFT_STEP_CAUSE",
    "ThreadLeft",
    "abort_step",
    "aborted_outcome",
    "end_left",
    "end_step",
    "finish_minted_thread",
    "live_entry",
    "thread_left",
    "write_member_ends",
]
