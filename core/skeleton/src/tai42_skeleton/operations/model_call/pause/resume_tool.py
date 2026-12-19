"""The model call's hidden resume tool, and its handlers of a run the platform takes down or gives up on.

The resume tool is what an answer to a paused model call's question fires: refused to any call but the platform's
own, it buffers the answer and drives the step at the last. The kill handler ends a step of a run taken down, and the
give-up handler a step whose resume the platform gave up on; each writes the step's thread first. Both handlers are
registered once, at import, and answer for the model call's own pauses alone.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import RunFailed
from tai42_contract.tools import TOOL_META_HIDDEN, TOOL_META_PAUSES, TOOL_META_RUN_KIND
from tai42_kit.interactions.park_giveup import ParkGiveUpFailure, ParkGiveUpOutcome, register_park_giveup_handler
from tai42_kit.interactions.park_index import ResolutionMissingError
from tai42_kit.interactions.park_kill import register_park_kill_handler

from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL, MODEL_CALL_RUN_KIND
from tai42_skeleton.operations.model_call.pause.errors import PauseBarrierNotFoundError
from tai42_skeleton.operations.model_call.pause.index import pause_index, pause_index_configured
from tai42_skeleton.operations.model_call.pause.persist import chain_from_entry
from tai42_skeleton.operations.model_call.pause.resume import (
    deliver_end,
    raise_failed_end,
    record_end,
    resume_model_call,
)
from tai42_skeleton.operations.model_call.pause.takedown import end_step

logger = logging.getLogger(__name__)

#: The tool face's declarations of the resume tool.
RESUME_TOOL_META = {TOOL_META_HIDDEN: True, TOOL_META_PAUSES: True, TOOL_META_RUN_KIND: MODEL_CALL_RUN_KIND}


async def model_call_resume(interaction_id: str, ask_result: Any, answered_by: str) -> Any:
    """Resume a paused model call with the answer to one of its questions.

    Args:
        interaction_id: The question answered.
        ask_result: The answer, as a waiting ``ask`` would have returned it.
        answered_by: Who resolved the question; the run goes on the same whoever it was.
    """
    await tai42_app.interactions.assert_resume_authorized(interaction_id)
    return raise_failed_end(await resume_model_call(interaction_id, ask_result))


def register_model_call_resume_tool() -> None:
    """Register the hidden resume tool."""
    tai42_app.tools.tool(name=MODEL_CALL_RESUME_TOOL, tags={"model-call"}, meta=RESUME_TOOL_META, force=True)(
        model_call_resume
    )


async def _owned_entry(interaction_id: str) -> dict[str, Any] | None:
    """The model call's entry for ``interaction_id``, or ``None`` where it holds none or has no index."""
    if not pause_index_configured():
        return None
    return await pause_index().read_entry(interaction_id)


async def model_call_kill_handler(node: str, reason: str) -> bool:
    """End the step ``node`` belongs to for a run taken down; return whether the model call owns ``node``.

    A live step is ended under its lease, its thread written first (a lease a drive holds raises, so the platform
    redelivers the kill at the drive's end; a thread held past the bound raises the same way). A resolved step that
    delivered its end drops its record; an aborted one keeps it for a resume in flight to land on.
    """
    entry = await _owned_entry(node)
    if entry is None:
        return False
    index = pause_index()
    kind = index.tombstone_kind(entry)
    if kind == "detached":
        return True
    if kind == "resolved":
        thread_key, step = index.tombstone_coordinates(entry)
        record = await index.read_resolution(thread_key, step)
        if record is None or record.resolution != "aborted":
            await index.drop_resolution(thread_key, step, member_ids=[node])
        return True
    lease = index.claim(entry["thread_key"], entry["superstep_id"])
    await lease.acquire()
    try:
        logger.info("model call: step %s of %s taken down (%s)", entry["superstep_id"], entry["thread_key"], reason)
        await end_step(lease, reason, entry=entry)
    finally:
        await lease.close()
    return True


async def model_call_giveup_handler(interaction_id: str, failure: ParkGiveUpFailure) -> ParkGiveUpOutcome | None:
    """End a step the platform gave up resuming: its thread written with the give-up's cause, the run failed.

    A step resolved before delivers its recorded end again.
    """
    entry = await _owned_entry(interaction_id)
    if entry is None:
        return None
    index = pause_index()
    kind = index.tombstone_kind(entry)
    if kind == "detached":
        return None
    if kind == "resolved":
        thread_key, step = index.tombstone_coordinates(entry)
        record = await index.read_resolution(thread_key, step)
        if record is None:
            raise ResolutionMissingError(thread_key, step)
        return ParkGiveUpOutcome(await deliver_end(record))
    thread_key, step = entry["thread_key"], entry["superstep_id"]
    async with index.claim(thread_key, step) as lease:
        barrier = await index.read_barrier(thread_key, step)
        if barrier is None:
            raise PauseBarrierNotFoundError(thread_key, step)
        record = await record_end(
            lease,
            barrier,
            RunFailed(outcome=dict(failure.outcome)),
            chain_from_entry(entry),
            withdrawn_for=failure.message,
            entry=entry,
            aborted=False,
        )
    return ParkGiveUpOutcome(await deliver_end(record))


register_park_kill_handler(model_call_kill_handler, continuation_tool=MODEL_CALL_RESUME_TOOL)
register_park_giveup_handler(model_call_giveup_handler)


__all__ = [
    "RESUME_TOOL_META",
    "model_call_giveup_handler",
    "model_call_kill_handler",
    "model_call_resume",
    "register_model_call_resume_tool",
]
