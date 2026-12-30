"""The give-up of a park whose resume was never driven within its horizon, and the resume's dead letter.

Past the continuation-due record's deadline the reaper attempts :func:`deliver_park_giveup` off the
record alone. The park is given up through the driver that holds it (:func:`tai42_kit.interactions.park_wait.give_up`),
in the same frame a receiver-less drive of the park runs in
(:func:`~tai42_skeleton.interactions.continuation_frame.continuation_scope`); when no driver holds the park, the
platform delivers the run's single FAILED through the same delivery ladder a drive's terminal takes. At the give-up's
bound the answer is abandoned: a run that waits for the park's end and cannot be told is given up on in its turn, and
a give-up that fails there counts as no driver having ended the park.
"""

from __future__ import annotations

import logging
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from typing import Any, Final

from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    RunFailed,
    RunIdentityUnboundError,
    RunTerminalFailed,
    deferred_binding_scope,
    follow_up_scope,
)
from tai42_contract.states import SubjectCandidates
from tai42_contract.tools import RunDelivery, run_delivery
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure
from tai42_kit.interactions.park_wait import give_up, unbound_failure

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.interactions.bound_raise import log_raise_and_go_on_at_bound
from tai42_skeleton.interactions.continuation import giveup_drive_value
from tai42_skeleton.interactions.continuation_due import clear_due, ticket_stands
from tai42_skeleton.interactions.continuation_frame import continuation_scope
from tai42_skeleton.interactions.delivery_ladder import (
    deliver_run_outcome,
    deliver_terminal,
    end_unbound_run,
    is_nonterminal,
    named_run,
)
from tai42_skeleton.interactions.run_end import TakenEnd, answering_run, take_run_end
from tai42_skeleton.interactions.store import ContinuationDue, InteractionStore
from tai42_skeleton.tools.stage_frames import drive_output_stages

__all__ = ["deliver_park_giveup"]

logger = logging.getLogger(__name__)


# The failed-terminal outcome the platform delivers for a resume never driven within its horizon. The
# delivery tool surfaces a FAILED status as its uniform notice and ignores this ``result``; a
# subject-tracked give-up stores it as the failure error a subject owner reads.
_RESUME_ABANDONED_OUTCOME: Final[dict[str, Any]] = {"tai42:resume_abandoned": True}


def _abandoned_failure(interaction_id: str, *, at_bound: bool) -> ParkGiveUpFailure:
    """The failure a park whose resume was never driven is given up with; at the bound its answer is abandoned."""
    return ParkGiveUpFailure(
        _RESUME_ABANDONED_OUTCOME,
        f"Resume of interaction '{interaction_id}' was abandoned: its answer was never driven within the "
        "redelivery horizon",
        "ResumeAbandoned",
        ErrorKind.UNAVAILABLE,
        True,
        answer_abandoned=at_bound,
    )


def _park_scope(due: ContinuationDue, *, unbound: bool = False) -> AbstractAsyncContextManager[None]:
    """The park's continuation frame (:func:`continuation_scope`), entered as a receiver-less drive's."""
    return continuation_scope(
        due.identity,
        due.fingerprint,
        due.interaction_id,
        due.state_context,
        due.caller_ask_landing,
        due.chain_keys,
        due.record_frames,
        receives_outcome=False,
        unbound=unbound,
    )


async def _give_up_through_driver(due: ContinuationDue, failure: ParkGiveUpFailure, *, at_bound: bool) -> Any:
    """The kit's give-up of ``due``'s park with ``failure``: what it returned, ``None`` where it raised at the bound.

    The kit returns ``None`` where no driver ended the park. A raise goes as :func:`log_raise_and_go_on_at_bound` says;
    at the bound the close then goes on as though no driver had ended the park.
    """
    with log_raise_and_go_on_at_bound(
        at_bound,
        logger,
        "resume for interaction %s (run %s): its give-up at the bound failed; the close goes on as though no driver "
        "had ended the park",
        due.interaction_id,
        due.run_delivery_id,
    ):
        return await give_up(due.interaction_id, failure)
    return None


async def deliver_park_giveup(store: InteractionStore, due: ContinuationDue, *, at_bound: bool) -> None:
    """Give up on ``due``'s park, its resume never driven in time: its driver's give-up, else the run's FAILED.

    The park is read off its continuation-due record alone. The park is given up with the abandoned outcome through
    the driver that holds it (:func:`tai42_kit.interactions.park_wait.give_up`), which tells every run waiting for
    its end, ``at_bound`` saying the answer is abandoned, in the SAME frame a receiver-less drive of this park runs in —
    the park's continuation frame (:func:`continuation_scope`), entered once around the give-up's
    fire and the delivery: the run's stored delivery and deferred binding, and the park's
    continuation identity, key fingerprint, records, origin, chain lineage, state context, caller-ask landing
    and captured preset output stages (a give-up settling a chained terminal applies the chained
    stages).

    A give-up that raises before the bound, or returns a value a drive would refuse (the
    :class:`~tai42_skeleton.tools.run_value.ToolResultEncodingError` of :func:`giveup_drive_value`),
    propagates with nothing delivered, the record standing for the next attempt; at the bound its raise counts as no
    driver having ended the park (:func:`_give_up_through_driver`). Then, as a drive's
    terminal, the end is delivered only while the record stands (:func:`ticket_stands`): a kill that
    took the run meanwhile owns its end. The outermost outcome the give-up returns is delivered exactly
    as a drive's would be: reduced to the value a drive returns, a handled answer is delivered
    SUCCEEDED after the park's terminal stages map it (a stage's refusal is delivered as the preset's
    FAILED), a ``RunEnd`` SUCCEEDED as it is and a ``RunFailed`` FAILED, each under the id of the run it names, a
    re-park nothing. Where no driver ended the park, a park with a run has the run's single FAILED
    delivered; a park with no run (a session's ask) has nothing delivered and its record left standing for its close
    at the give-up's bound. Before the bound the record is otherwise cleared; at the bound the close clears it. A raise
    after the give-up returned propagates, the record standing.

    A park whose identity the builder refuses is given up the same way with the refusal, no identity bound, so every run
    that waits for it is told. Its run, the one its driver's end names or its own, then ends through
    :func:`~tai42_skeleton.interactions.delivery_ladder.end_unbound_run`; a park with no run that no driver ended has
    none to end.
    """
    run_delivery_id = due.run_delivery_id
    candidates = due.addressed_subjects
    delivery_ctx = run_delivery(RunDelivery(run_delivery_id, due.delivery) if run_delivery_id is not None else None)
    async with AsyncExitStack() as frame:
        refusal: IdentityBindError | None = None
        failure = _abandoned_failure(due.interaction_id, at_bound=at_bound)
        try:
            await frame.enter_async_context(_park_scope(due))
        except IdentityBindError as exc:
            refusal = exc
            failure = unbound_failure(RunIdentityUnboundError(str(exc)), answer_abandoned=at_bound)
            await frame.enter_async_context(_park_scope(due, unbound=True))
        with (
            delivery_ctx,
            deferred_binding_scope(due.deferred_binding),
            follow_up_scope(due.follow_up),
            drive_output_stages(due.deferred_output_stages),
            answering_run(),
        ):
            handled = await _give_up_through_driver(due, failure, at_bound=at_bound)
        value = None if handled is None else giveup_drive_value(due.tool, handled)
        if handled is None and run_delivery_id is None:
            return
        if not await ticket_stands(store, due.interaction_id, run_delivery_id, due.state_context):
            return
        if refusal is not None:
            if not is_nonterminal(handled):
                await end_unbound_run(
                    store,
                    interaction_id=due.interaction_id,
                    refusal=refusal,
                    run_delivery_id=named_run(handled) or run_delivery_id,
                    candidates=candidates,
                    park_context=due.state_context,
                )
        elif handled is None:
            await _deliver_abandoned(store, due, candidates)
        else:
            try:
                end = await take_run_end(
                    value,
                    run_delivery_id=run_delivery_id,
                    stages=due.deferred_output_stages,
                    deferred_binding=due.deferred_binding,
                    follow_up=due.follow_up,
                )
            except RunTerminalFailed as exc:
                end = TakenEnd(RunFailed(outcome=exc.outcome, reply=exc.reply), run_delivery_id, None, None)
            await deliver_run_outcome(
                store,
                interaction_id=due.interaction_id,
                result=end.result,
                delivery=due.delivery,
                run_delivery_id=end.run_delivery_id,
                candidates=candidates,
                deferred_binding=end.deferred_binding,
                follow_up=end.follow_up,
            )
        if not at_bound:
            await clear_due(store, due.interaction_id)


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
