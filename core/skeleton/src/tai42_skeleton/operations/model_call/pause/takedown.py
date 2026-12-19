"""Ending a paused step without resuming it: its thread written, then the step finalized.

Before a step is ended, each member's tool call place in the thread is written with the answer the step buffered for
it, as the resume would have put it, else ``withdrawn: <cause>``; so no thread keeps a pause marker after a takedown.
A thread that no longer holds the step is written nothing, and the step is ended all the same. The kill handler, the
give-up handler, a later call on the thread and a drive that left its own step end a step through this one module.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from langchain_core.messages import ToolMessage
from langgraph.graph import START, MessagesState, StateGraph
from tai42_contract.interactions import RunFailed
from tai42_kit.interactions.park_index import Barrier, DriveLease
from tai42_kit.llm.thread_write import write_thread_messages

from tai42_skeleton.operations.model_call.names import split_pause_thread_key
from tai42_skeleton.operations.model_call.pause.errors import PauseBarrierNotFoundError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import answered_message, paused_slots
from tai42_skeleton.operations.model_call.thread_store import mark_minted_thread_finished, thread_saver

logger = logging.getLogger(__name__)


def aborted_outcome(cause: str) -> RunFailed:
    """The failed end of a run taken down, its cause named."""
    return RunFailed(outcome={"status": "aborted", "reason": cause})


def _writes_nothing(state: MessagesState) -> dict[str, Any]:
    return {}


async def write_member_ends(thread_key: str, barrier: Barrier, cause: str) -> None:
    """Write each member's place in the step's thread: its buffered answer, else ``withdrawn: <cause>``.

    A thread whose store holds no checkpoint is written nothing; a member whose place the thread no longer holds as a
    pause is passed over.
    """
    provider, stored_name = split_pause_thread_key(thread_key)
    graph = StateGraph(MessagesState)
    graph.add_node("written", _writes_nothing)
    graph.add_edge(START, "written")
    writer = graph.compile(checkpointer=await thread_saver(provider))
    config: Any = {"configurable": {"thread_id": stored_name}}
    snapshot = await writer.aget_state(config)
    if snapshot.created_at is None:
        logger.info("model call: thread %s no longer holds its paused step; nothing is written", thread_key)
        return
    slots = paused_slots(snapshot.values.get("messages", []))
    messages: list[ToolMessage] = [
        answered_message(slots[member], barrier.outputs.get(member, f"withdrawn: {cause}"))
        for member in barrier.expected
        if member in slots
    ]
    if messages:
        await write_thread_messages(writer, config, messages)


async def finish_minted_thread(entry: Mapping[str, Any]) -> None:
    """Mark the thread of ``entry`` finished where it was minted for the run, the run having ended."""
    if entry["minted"]:
        await mark_minted_thread_finished(entry["provider"], entry["stored_name"])


async def end_step(lease: DriveLease, cause: str, *, entry: Mapping[str, Any] | None) -> RunFailed:
    """End the step ``lease`` holds as a takedown: its thread written, the run's other ends dropped, the step aborted.

    ``entry`` is an entry of the step, by which a thread minted for the run is marked finished; ``None`` where none is
    left, or where the run's own end marks the thread. Returns the step's end.
    """
    index = pause_index()
    barrier = await index.read_barrier(lease.thread_id, lease.step)
    if barrier is None:
        raise PauseBarrierNotFoundError(lease.thread_id, lease.step)
    await write_member_ends(lease.thread_id, barrier, cause)
    await index.drop_run_resolutions(lease.thread_id, keep=lease.step)
    ended = aborted_outcome(cause)
    await index.finalize(lease, member_ids=list(barrier.expected), resolution="aborted", value=ended)
    if entry is not None:
        await finish_minted_thread(entry)
    return ended


__all__ = ["aborted_outcome", "end_step", "finish_minted_thread", "write_member_ends"]
