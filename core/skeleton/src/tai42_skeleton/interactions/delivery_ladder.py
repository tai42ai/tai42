"""The one platform ladder a resumed run's TERMINAL is delivered through.

Fire the run's out-of-band address, else park a waiting outcome on its subject, else drop. Every
rung is IDEMPOTENT, keyed by the run's per-run ``completion_id``: an address fire dedupes and a
waiting outcome writes once, so a redelivery of the same terminal lands once. A park whose
continuation identity cannot be bound ends here too (:func:`end_unbound_park`), and so does the run
of a question whose identity was refused (:func:`end_unbound_run`).
"""

from __future__ import annotations

import logging
from typing import Any, Final, Literal

from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    PARK_COMPLETION_WITHDRAWN,
    DeferredBinding,
    ParkSignal,
    RunEnd,
    RunFailed,
    RunFollowUp,
    RunIdentityUnboundError,
    follow_up_scope,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import DeliveryAddress
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.interactions.park_turn_writes import finish_turn_writes_unmade, held_turn
from tai42_skeleton.interactions.run_completion import apply_deferred_binding, run_completion_id
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.runs.chokepoint import delivery_fire
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.utils.finite_json import UnstorableJsonError

# The failed-terminal outcome of a park whose continuation identity cannot be bound: the refusal's
# one text, which a subject-tracked failure stores as the error a subject owner reads.
_IDENTITY_UNBOUND_OUTCOME_KEY: Final[str] = "tai42:identity_unbound"
# The failed-terminal outcome a subject-tracked run is stored with where its own outcome is one JSON
# cannot carry: the refusal's text, the error a subject owner reads.
_OUTCOME_NOT_JSON_OUTCOME_KEY: Final[str] = "tai42:outcome_not_json"

logger = logging.getLogger(__name__)


def is_nonterminal(result: Any) -> bool:
    """Whether a resume's return is a park signal, not a terminal to deliver.

    A ``SuspendedInteraction`` (the run re-parked on a new ask) and a ``ResumeBuffered`` (the run still
    waits on others) are non-terminal: nothing is delivered and the open question carries the run's
    delivery forward. So is a ``ResumeHandedOff``: the end is another's to deliver.
    """
    return isinstance(result, ParkSignal)


def named_run(end: Any) -> str | None:
    """The run ``end`` names as the one it is the end of; ``None`` for a value that names none."""
    return end.run_delivery_id if isinstance(end, RunEnd | RunFailed) else None


async def leave_running_membership(
    store: InteractionStore, *, interaction_id: str, candidates: SubjectCandidates | None
) -> None:
    """Drop a run's ``running`` subject-index membership; a no-op for a run with no subject.

    Opens its own client — a detached drive and a kill's completion outlive the door's connection.
    """
    if candidates is None or not candidates.by_kind:
        return
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        await store.leave_subject_index(r, interaction_id=interaction_id, candidates=candidates)


async def end_unbound_park(
    store: InteractionStore,
    *,
    interaction_id: str,
    refusal: IdentityBindError | RunIdentityUnboundError,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
) -> None:
    """End a park whose continuation identity cannot be bound: FAILED with the refusal's text, nothing fired.

    A run with no bound principal starts nothing, so its address is never fired; the ``failed``
    waiting outcome carrying the text is parked on the run's subject where it has one. The
    refusal is logged once at error, so a run with no subject still ends visibly.
    """
    logger.error(
        "interaction %s (run %s) ends failed; nothing is delivered to its address: %s",
        interaction_id,
        run_delivery_id,
        refusal,
    )
    if candidates is None or not candidates.by_kind:
        return
    await deliver_terminal(
        store,
        interaction_id=interaction_id,
        outcome={_IDENTITY_UNBOUND_OUTCOME_KEY: str(refusal)},
        status=PARK_COMPLETION_FAILED,
        delivery=None,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
    )


async def end_unbound_run(
    store: InteractionStore,
    *,
    interaction_id: str,
    refusal: IdentityBindError,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    park_context: StateContext | None,
) -> None:
    """End the run of a question whose identity was refused (:func:`end_unbound_park`).

    What the turn of ``park_context`` held for the reply is finished unmade: the run ends without one.
    """
    await end_unbound_park(
        store,
        interaction_id=interaction_id,
        refusal=refusal,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
    )
    await finish_turn_writes_unmade(held_turn(park_context))


async def deliver_terminal(
    store: InteractionStore,
    *,
    interaction_id: str,
    outcome: Any,
    status: str,
    delivery: DeliveryAddress | None,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    reply: str | None = None,
) -> None:
    """Deliver a run's TERMINAL through the ladder — fire the address, else subject-track, else drop.

    The address rung fires the door's address with ``status`` for every terminal. The subject rung
    parks a waiting outcome for a ``succeeded`` or ``failed`` terminal; a ``withdrawn`` terminal (the
    platform took the run down on purpose) has no outcome for anyone to take, so it only leaves the
    subject index. Every rung is IDEMPOTENT, keyed by the run's ``completion_id`` (from
    ``run_delivery_id``): the address fire dedupes on it (``completion_delivery``), the waiting
    outcome writes once, so a redelivery of the same terminal lands once. A ``withdrawn`` fire
    anchors no record: a run that continues after a kill inside its own chain re-parks under the
    same id and its real terminal is still delivered. An interaction reaching delivery with NO
    stored ``run_delivery_id`` RAISES loudly — a park that stored none is a platform bug, never a
    per-interaction fallback id. A transient failure of the fire propagates, so the caller keeps the
    due record for the reaper.

    It enters no frame of its own: it runs inside the continuation frame its caller holds
    (:func:`~tai42_skeleton.interactions.continuation_frame.continuation_frame`), so the address rung's
    dispatch and every write it reaches carry the ``continuation`` door.

    ``reply`` is the participant-facing text a target's failure carries
    (:class:`~tai42_contract.interactions.RunTerminalFailed` / :class:`RunFailed` ``reply``): the
    address fire carries it as the payload's ``reply`` key on a ``failed`` terminal, and the key is
    absent when there is none. Only a failed terminal carries a reply, so a reply on any other
    status RAISES (a platform bug). The subject rung stores only the opaque ``outcome``.
    """
    if reply is not None and status != PARK_COMPLETION_FAILED:
        raise ValueError(
            f"only a failed terminal carries a reply; interaction {interaction_id!r} has status {status!r}"
        )
    if run_delivery_id is None:
        raise RuntimeError(
            f"interaction {interaction_id!r} reached delivery with no stored run_delivery_id "
            "(a parkable run always mints one at its outermost start)"
        )
    completion_id = run_completion_id(run_delivery_id)
    if delivery is not None and delivery.tool is not None:
        door_context = current_state_context()
        if door_context is None:
            raise RuntimeError(f"interaction {interaction_id!r} delivers its terminal outside its continuation frame")
        payload = {
            **(delivery.context or {}),
            "thread_id": door_context.thread,
            "result": outcome,
            "completion_id": completion_id,
            "status": status,
        }
        if reply is not None:
            payload["reply"] = reply
        # Fire the door's address under the platform's delivery-fire context so the address tool
        # passes ``assert_delivery_authorized`` — the ONE place an address is fired.
        with delivery_fire(completion_id):
            await tai42_app.tools.run_tool(delivery.tool, payload)
        # The run is complete: drop its ``running`` subject-index membership (an answered park kept
        # it while the run drove). The subject-track rung does this through ``add_outcome``; the
        # address rung must do it too, after the fire so a fire failure leaves it for a redelivery.
        await leave_running_membership(store, interaction_id=interaction_id, candidates=candidates)
        return
    if candidates is not None and candidates.by_kind and status == PARK_COMPLETION_WITHDRAWN:
        # A deliberate takedown with no address: nothing to take, so no waiting outcome — only the
        # run's ``running`` subject-index membership leaves (a pending park's prune already left it).
        await leave_running_membership(store, interaction_id=interaction_id, candidates=candidates)
        return
    if candidates is not None and candidates.by_kind:
        await _park_waiting_outcome(
            store,
            interaction_id=interaction_id,
            completion_id=completion_id,
            outcome=outcome,
            status=status,
            run_delivery_id=run_delivery_id,
            candidates=candidates,
        )
        return
    # Nobody waits on this run and nothing tracks it (a receiver-less run with no subject): the
    # outcome has no destination. A legitimate terminal, logged rather than delivered.
    logger.info(
        "interaction %s reached a terminal with no delivery address and no subject to track; outcome dropped",
        interaction_id,
    )


async def _park_waiting_outcome(
    store: InteractionStore,
    *,
    interaction_id: str,
    completion_id: str,
    outcome: Any,
    status: str,
    run_delivery_id: str,
    candidates: SubjectCandidates,
) -> None:
    """Park the terminal as a waiting outcome for whoever next runs on the subject.

    Its Redis TTL is a BACKSTOP at twice the retention horizon; the reaper's retention sweep drops it
    one horizon out with a loud event, so it never leaves silently by the TTL alone. An outcome the
    store refuses as one JSON cannot carry is parked FAILED instead, its outcome the refusal's text,
    logged with its traceback: the refusal holds on every redelivery, so the run ends on it.
    """
    async with client_ctx(RedisClient, interactions_settings().redis) as r:

        async def park(waiting_status: Literal["finished", "failed"], result: Any) -> None:
            await store.add_outcome(
                r,
                completion_id=completion_id,
                interaction_id=interaction_id,
                status=waiting_status,
                result=result,
                candidates=candidates,
                retention_ttl=2 * interactions_settings().idle_ttl_seconds,
                run_delivery_id=run_delivery_id,
            )

        try:
            await park("finished" if status == PARK_COMPLETION_SUCCEEDED else "failed", outcome)
        except UnstorableJsonError as refusal:
            logger.exception(
                "interaction %s (run %s) ends failed; its outcome cannot be stored", interaction_id, run_delivery_id
            )
            await park("failed", {_OUTCOME_NOT_JSON_OUTCOME_KEY: str(refusal)})


async def deliver_run_outcome(
    store: InteractionStore,
    *,
    interaction_id: str,
    result: Any,
    delivery: DeliveryAddress | None,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None,
    deferred_binding: DeferredBinding | None,
    follow_up: RunFollowUp | None,
) -> None:
    """Deliver a run's outermost outcome to the run's address with no live receiver.

    A still-parked step (a re-park, a buffered step) delivers nothing; a :class:`RunFailed` delivers
    FAILED with its outcome and its ``reply``; any other value is a SUCCESS: the run's deferred door binding updates
    apply over it, then SUCCEEDED is delivered and the run's ``follow_up`` started over it.
    """
    if is_nonterminal(result):
        return
    if isinstance(result, RunFailed):
        await deliver_terminal(
            store,
            interaction_id=interaction_id,
            outcome=result.outcome,
            status=PARK_COMPLETION_FAILED,
            delivery=delivery,
            run_delivery_id=run_delivery_id,
            candidates=candidates,
            reply=result.reply,
        )
        return
    await apply_deferred_binding(deferred_binding, result)
    await deliver_terminal(
        store,
        interaction_id=interaction_id,
        outcome=result,
        status=PARK_COMPLETION_SUCCEEDED,
        delivery=delivery,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
    )
    await start_follow_up(follow_up, result)


async def start_follow_up(follow_up: RunFollowUp | None, result: Any) -> None:
    """Run the tool that follows a run up over ``result``, the run's good end; a no-op where nothing follows it.

    It is run as the run's address is fired: in the run's own frame, under the platform's delivery-fire context, with
    the opaque context's keys, the ``result`` and the run's ``completion_id``, by which the tool starts nothing twice
    where a delivery is made again. A failure propagates, so the caller keeps the due record for the reaper.
    """
    if follow_up is None:
        return
    if follow_up.run_delivery_id is None:
        raise RuntimeError(f"the follow-up {follow_up.tool!r} of an ended run names no run")
    completion_id = run_completion_id(follow_up.run_delivery_id)
    payload = {**follow_up.context, "result": result, "completion_id": completion_id}
    with follow_up_scope(None), delivery_fire(completion_id):
        await tai42_app.tools.run_tool(follow_up.tool, payload)
