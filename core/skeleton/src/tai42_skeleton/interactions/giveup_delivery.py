"""The give-up of a park whose resume was never driven within its horizon, and the resume's dead letter.

Past the continuation-due record's deadline the reaper attempts :func:`deliver_park_giveup` off the
record alone. The driver that parked is asked first, through the registered give-up handlers, in the
same frame a receiver-less drive of the park runs in
(:func:`~tai42_skeleton.interactions.continuation_frame.continuation_scope`); when no driver owns a record
of the park, the platform delivers the run's single FAILED through the same delivery ladder a drive's
terminal takes. At the give-up's bound :func:`fire_and_deliver_resume_at_bound` fires the park's keys
through the kill seam and delivers the run's FAILED itself.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, AbstractContextManager, AsyncExitStack, nullcontext
from typing import Any, Final

from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import PARK_COMPLETION_FAILED, RunFailed, RunTerminalFailed
from tai42_contract.states import SubjectCandidates
from tai42_contract.tools import RunDelivery, run_delivery
from tai42_kit.interactions.park_giveup import ParkGiveUpFailure, fire_park_giveup

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.interactions.continuation import (
    apply_terminal_stages,
    clear_due,
    giveup_drive_value,
    ticket_stands,
)
from tai42_skeleton.interactions.continuation_frame import continuation_scope
from tai42_skeleton.interactions.delivery_ladder import deliver_run_outcome, deliver_terminal, end_unbound_park
from tai42_skeleton.interactions.kill import fire_park_lineage
from tai42_skeleton.interactions.park_turn_writes import finish_turn_writes_unmade, held_turn
from tai42_skeleton.interactions.store import ContinuationDue, InteractionStore
from tai42_skeleton.tools.stage_frames import drive_output_stages

__all__ = ["RESUME_ABANDONED_REASON", "deliver_park_giveup", "fire_and_deliver_resume_at_bound"]


# The failed-terminal outcome the platform delivers for a resume never driven within its horizon. The
# delivery tool surfaces a FAILED status as its uniform notice and ignores this ``result``; a
# subject-tracked give-up stores it as the failure error a subject owner reads.
_RESUME_ABANDONED_OUTCOME: Final[dict[str, Any]] = {"tai42:resume_abandoned": True}

#: The reason the resume's dead letter fires the park's keys through the kill seam with.
RESUME_ABANDONED_REASON: Final[str] = (
    "the run was abandoned: its resume was never driven and its give-up never completed"
)


def _abandoned_failure(interaction_id: str) -> ParkGiveUpFailure:
    """The failure a give-up handler is handed for a park whose resume was abandoned."""
    return ParkGiveUpFailure(
        _RESUME_ABANDONED_OUTCOME,
        f"Resume of interaction '{interaction_id}' was abandoned: its answer was never driven within the "
        "redelivery horizon",
        "ResumeAbandoned",
        ErrorKind.UNAVAILABLE,
        True,
    )


def _due_candidates(due: ContinuationDue) -> SubjectCandidates | None:
    """The subjects ``due``'s park addressed, ``None`` where it captured no state context."""
    return due.state_context.addressed_subjects() if due.state_context is not None else None


def _park_scope(due: ContinuationDue) -> AbstractAsyncContextManager[None]:
    """The park's continuation frame (:func:`continuation_scope`), entered as a receiver-less drive's."""
    return continuation_scope(
        due.identity,
        due.fingerprint,
        due.interaction_id,
        due.state_context,
        due.caller_ask_landing,
        due.chain_keys,
        receives_outcome=False,
    )


async def deliver_park_giveup(store: InteractionStore, due: ContinuationDue) -> None:
    """Give up on ``due``'s park, its resume never driven in time: its driver's give-up, else the run's FAILED.

    The park is read off its continuation-due record alone. The driver that parked owns the routing
    its run captured (a chained caller, a parent run waiting on it), so the platform first asks the
    registered give-up handlers (:func:`tai42_kit.interactions.park_giveup.fire_park_giveup`) to end
    the park with the abandoned outcome, in the SAME frame a receiver-less drive of this park runs in —
    the park's continuation frame (:func:`continuation_scope`), entered once around the handler's
    fire and the delivery: the run's stored delivery and deferred binding, and the park's
    continuation identity, key fingerprint, origin, chain lineage, state context, caller-ask landing
    and captured preset output stages (a handler settling a chained terminal applies the chained
    stages).

    A handler that raises, or returns a value a drive would refuse (the
    :class:`~tai42_skeleton.tools.run_value.ToolResultEncodingError` of :func:`giveup_drive_value`),
    propagates with nothing delivered, the record standing for the next attempt. Then, as a drive's
    terminal, the end is delivered only while the record stands (:func:`ticket_stands`): a kill that
    took the run meanwhile owns its end. The outermost outcome a handler returns is delivered exactly
    as a drive's would be: reduced to the value a drive returns, a handled answer is delivered
    SUCCEEDED after the park's terminal stages map it (a stage's refusal is delivered as the preset's
    FAILED), a ``RunFailed`` FAILED, a re-park nothing; then the record is cleared. With no handler's
    outcome, a park with a run has the run's single FAILED delivered and its record cleared; a park
    with no run (a session's ask) has nothing delivered and its record left standing for its close at
    the give-up's bound.

    A park identity the builder refuses asks no handler: the park ends through
    :func:`~tai42_skeleton.interactions.delivery_ladder.end_unbound_park` (a park with no run delivers
    nothing), what its turn held for the reply is finished unmade, and the record is cleared.
    """
    from tai42_skeleton.tools.state_binding import deferred_binding_scope

    run_delivery_id = due.run_delivery_id
    candidates = _due_candidates(due)
    deferred_ctx: AbstractContextManager[Any] = (
        deferred_binding_scope(due.deferred_binding, dict(due.run_input), due.door_id)
        if due.deferred_binding is not None and due.run_input is not None and due.door_id is not None
        else nullcontext()
    )
    delivery_ctx = run_delivery(RunDelivery(run_delivery_id, due.delivery) if run_delivery_id is not None else None)
    async with AsyncExitStack() as frame:
        try:
            await frame.enter_async_context(_park_scope(due))
        except IdentityBindError as refusal:
            await end_unbound_park(
                store,
                interaction_id=due.interaction_id,
                refusal=refusal,
                run_delivery_id=run_delivery_id,
                candidates=candidates if run_delivery_id is not None else None,
            )
            await finish_turn_writes_unmade(held_turn(due.state_context))
            await clear_due(store, due.interaction_id)
            return
        with delivery_ctx, deferred_ctx, drive_output_stages(due.deferred_output_stages):
            handled = await fire_park_giveup(due.interaction_id, _abandoned_failure(due.interaction_id))
        value = None if handled is None else giveup_drive_value(due.tool, handled)
        if handled is None and run_delivery_id is None:
            return
        if not await ticket_stands(store, due.interaction_id, run_delivery_id, due.state_context):
            return
        if handled is None:
            await _deliver_abandoned(store, due, candidates)
            await clear_due(store, due.interaction_id)
            return
        try:
            result = await apply_terminal_stages(due.deferred_output_stages, value)
        except RunTerminalFailed as exc:
            result = RunFailed(outcome=exc.outcome, reply=exc.reply)
        await deliver_run_outcome(
            store,
            interaction_id=due.interaction_id,
            result=result,
            delivery=due.delivery,
            run_delivery_id=run_delivery_id,
            candidates=candidates,
            deferred_binding=due.deferred_binding,
            run_input=due.run_input,
            door_id=due.door_id,
        )
        await clear_due(store, due.interaction_id)


async def fire_and_deliver_resume_at_bound(store: InteractionStore, due: ContinuationDue) -> None:
    """The resume's dead letter: the park's keys fired through the kill seam, then its FAILED; the record stands.

    The park's key and each chained-call key of its lineage are fired with
    :data:`RESUME_ABANDONED_REASON` (:func:`~tai42_skeleton.interactions.kill.fire_park_lineage` at the
    bound: each raise logged and the fire going on, a live drive's ``DriveInProgressError`` aside,
    which propagates). Where the park has a run, the run's single FAILED is then delivered in the
    park's continuation frame; a raise of it propagates, the record standing. A park with no run has
    no end to deliver.
    """
    await fire_park_lineage(
        due.interaction_id,
        due.chain_keys,
        continuation_tool=due.tool,
        reason=RESUME_ABANDONED_REASON,
        fired=set(),
        at_bound=True,
    )
    if due.run_delivery_id is None:
        return
    async with _park_scope(due):
        await _deliver_abandoned(store, due, _due_candidates(due))


async def _deliver_abandoned(
    store: InteractionStore, due: ContinuationDue, candidates: SubjectCandidates | None
) -> None:
    """Deliver the run's single FAILED for an abandoned park no driver ended."""
    await deliver_terminal(
        store,
        interaction_id=due.interaction_id,
        outcome=_RESUME_ABANDONED_OUTCOME,
        status=PARK_COMPLETION_FAILED,
        delivery=due.delivery,
        run_delivery_id=due.run_delivery_id,
        candidates=candidates,
    )
