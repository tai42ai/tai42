"""The run that waits for a queued job: what the job carries of it, so a question the job asks finds its way back.

The caller of a waited branch receives a pause and never the end that follows it. The job therefore goes on as the
in-process call would: under the waiting run's own door, or, where that run dispatched the call under a chain
routing, as the call that routing names, whose end wakes the run.
"""

from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager, nullcontext
from typing import Any

from pydantic import BaseModel, ConfigDict
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    CallerAskLanding,
    ChainedResume,
    RunDoor,
    RunEndRecord,
    RunFollowUp,
    chained_lineage,
    current_caller_ask_landing,
    current_run_door,
    declare_holder_caller_ask_landing,
    deferred_binding_scope,
    follow_up_scope,
    get_chained_resume,
    get_resume_continuation_tool,
    reset_chained_resume,
    reset_resume_continuation_tool,
    reset_resumed_lineage,
    restore_caller_ask_landing,
    set_chained_resume,
    set_resume_continuation_tool,
    set_resumed_lineage,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.tools import RunDelivery, run_delivery

from tai42_kit.utils.schedule_subject import WAITING_RUN_ARG


class WaitingRun(BaseModel):
    """The run that waits for a job, as the job carries it.

    ``door`` is the run's own and ``landing`` the caller-ask declaration it stands under. ``routing`` is the chain
    routing the call was dispatched under, ``None`` where the run ends as the call does, and ``lineage`` the chained
    calls the run itself is nested in. ``end_record`` settles the end of a call that paused.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    door: RunDoor
    landing: CallerAskLanding | None
    routing: ChainedResume | None
    lineage: tuple[str, ...]
    end_record: RunEndRecord


def waiting_run() -> WaitingRun | None:
    """The run in force, for a job it waits for to carry; ``None`` outside any run.

    The run's state binding is taken: an end the job reaches after the run went on without it applies none of it.
    """
    door = current_run_door()
    if door is None:
        return None
    routing = get_chained_resume()
    lineage = chained_lineage()
    # The record is the job's run's, which stands behind the routing and never in the caller's own face.
    face = set_resume_continuation_tool(get_resume_continuation_tool())
    try:
        end_record = tai42_app.interactions.capture_run_end_record()
    finally:
        reset_resume_continuation_tool(face)
    if routing is not None:
        end_record = end_record.model_copy(update={"run_delivery_id": routing.chain_key, "nested": True})
    return WaitingRun(
        door=door, landing=current_caller_ask_landing(), routing=routing, lineage=lineage, end_record=end_record
    )


def pop_waiting_run(kwargs: dict[str, Any]) -> WaitingRun | None:
    """Strip :data:`WAITING_RUN_ARG` from ``kwargs`` and parse it into a :class:`WaitingRun`, ``None`` for none.

    Mutates ``kwargs`` in place so the reserved kwarg never reaches the tool. A malformed value raises loudly.
    """
    raw = kwargs.pop(WAITING_RUN_ARG, None)
    return None if raw is None else WaitingRun.model_validate(raw)


@contextmanager
def waited_job_frame(
    waiting: WaitingRun, follow_up: RunFollowUp | None, record_frames: Sequence[RecordFrame]
) -> Generator[None]:
    """Run the job ``waiting`` waits for inside: a question it asks is kept as one of the run's own.

    ``follow_up`` is what follows the call itself and ``record_frames`` the records it runs under, the run's dispatch
    of it among them.
    """
    door, interactions = waiting.door, tai42_app.interactions
    if follow_up is not None:
        follow_up = follow_up.model_copy(update={"run_delivery_id": waiting.end_record.run_delivery_id})
    elif waiting.routing is None:
        follow_up = door.follow_up
    holder = (
        nullcontext()
        if waiting.landing == door.caller_ask_landing
        else declare_holder_caller_ask_landing(waiting.landing)
    )
    with (
        run_delivery(RunDelivery(door.run_delivery_id, door.delivery)),
        restore_caller_ask_landing(door.caller_ask_landing),
        holder,
        _dispatched_by(waiting),
        interactions.run_end_record_bound(waiting.end_record),
        # The record's bind withholds both outside a drive.
        deferred_binding_scope(door.deferred_binding),
        follow_up_scope(follow_up),
        interactions.record_frames_bound(record_frames),
    ):
        yield


@contextmanager
def _dispatched_by(waiting: WaitingRun) -> Generator[None]:
    """Stand where the waiting run dispatched the call: under its routing, which notes the run's door as in force."""
    if waiting.routing is None:
        yield
        return
    door = waiting.door
    lineage = set_resumed_lineage(waiting.lineage)
    try:
        with (
            deferred_binding_scope(door.deferred_binding),
            follow_up_scope(door.follow_up),
            tai42_app.interactions.record_frames_bound(door.record_frames),
        ):
            routed = set_chained_resume(waiting.routing)
        try:
            yield
        finally:
            reset_chained_resume(routed)
    finally:
        reset_resumed_lineage(lineage)


__all__ = ["WaitingRun", "pop_waiting_run", "waited_job_frame", "waiting_run"]
