"""The delivery of a run's own end to the door it was started at, by work that is another run's.

A run that waited for another's end goes on where that end is delivered, and its own end is its own door's: read inline
by the receiver that waits there for it (:mod:`~tai42_skeleton.interactions.received_run`), else delivered
through the platform's one ladder (:mod:`~tai42_skeleton.interactions.delivery_ladder`) under the id of the run it is
the end of, about whom that run's door says.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.interactions import (
    RunDoor,
    RunEnd,
    RunFailed,
    RunIdentityUnboundError,
    deferred_binding_scope,
    follow_up_scope,
)
from tai42_contract.states import SubjectCandidates
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.continuation_frame import continuation_state
from tai42_skeleton.interactions.delivery_ladder import (
    deliver_run_outcome,
    end_unbound_park,
    is_nonterminal,
    named_run,
    start_follow_up,
)
from tai42_skeleton.interactions.received_run import TakenRun, receiver_of
from tai42_skeleton.interactions.run_completion import apply_deferred_binding
from tai42_skeleton.interactions.run_end import follow_up_of, take_run_end
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.interactions.waiter_doors import waiter_door
from tai42_skeleton.interactions.waiter_frame import door_frame

logger = logging.getLogger(__name__)

__all__ = ["deliver_run_end", "deliver_taken_run"]


async def deliver_run_end(end: Any, chain_key: str, *, refusal: RunIdentityUnboundError | None = None) -> None:
    """Hand ``end``, what the run waiting under ``chain_key`` came to, to the receiver that reads it, else its door.

    A receiver that waits inline for that run (:func:`~tai42_skeleton.interactions.received_run.receiver_of`) reads its
    end or its wait, and the door hears nothing. Else a wait is delivered nothing, and an end goes to the door held for
    the run through the ladder, under the run it names, else the door's.

    A bare value is the end of the door's run and has its deferred state binding applied and its follow-up started, but
    one that names another run, held where the door's run answered that run's question. An end that names its run is
    settled whole. With no
    door held the end has nowhere to go: it is logged and dropped. An end of a run taken down meanwhile is delivered
    nothing. A failure of the delivery propagates. Called in the waiting run's own frame
    (:func:`~tai42_skeleton.interactions.waiter_frame.waiter_frame`).

    ``refusal``: the run ended since its own identity was refused as it was woken. It ends as any park whose identity
    cannot be bound (:func:`~tai42_skeleton.interactions.delivery_ladder.end_unbound_park`): nothing is fired to its
    address and none of its state updates is made.
    """
    received = None if refusal is not None else await receiver_of(chain_key)
    if received is None and refusal is None and is_nonterminal(end):
        return
    door = await waiter_door(chain_key)
    named = named_run(end)
    if door is None:
        logger.error(
            "run %s, which waited on %s, %s with no door held for it; what it came to is dropped untaken",
            named,
            chain_key,
            "paused again" if is_nonterminal(end) else "ended",
        )
        return
    store = InteractionStore(interactions_settings().key_prefix)
    if refusal is not None:
        if not await _taken_down(store, door):
            await end_unbound_park(
                store,
                interaction_id=chain_key,
                refusal=refusal,
                run_delivery_id=named or door.run_delivery_id,
                candidates=_about(door),
            )
        return
    deferred = door.deferred_binding
    if deferred is not None and deferred.run_delivery_id != door.run_delivery_id:
        deferred = None
    # A bare value is the end of the door's run: what follows another run does not follow it.
    follow_up = door.follow_up if isinstance(end, RunEnd) else follow_up_of(door.follow_up, door.run_delivery_id)
    # Both are applied over the end here: neither is in force for what the delivery starts.
    with deferred_binding_scope(None), follow_up_scope(None):
        taken = await take_run_end(
            end,
            run_delivery_id=door.run_delivery_id,
            stages=None,
            deferred_binding=deferred,
            follow_up=follow_up,
        )
        if await _taken_down(store, door):
            return
        if received is None:
            await _deliver_at_door(store, TakenRun(taken, chain_key, door))
            return
        if not is_nonterminal(taken.result) and not isinstance(taken.result, RunFailed):
            await apply_deferred_binding(taken.deferred_binding, taken.result)
            await start_follow_up(taken.follow_up, taken.result)
        received.all_taken.append(TakenRun(taken._replace(deferred_binding=None, follow_up=None), chain_key, door))


async def deliver_taken_run(store: InteractionStore, taken: TakenRun) -> None:
    """Deliver the end a receiver took and never read to the door of its run, in that run's frame."""
    async with door_frame(taken.door):
        with deferred_binding_scope(None), follow_up_scope(None):
            if not await _taken_down(store, taken.door):
                await _deliver_at_door(store, taken)


async def _deliver_at_door(store: InteractionStore, taken: TakenRun) -> None:
    """Deliver the end of ``taken`` to its door through the ladder."""
    await deliver_run_outcome(
        store,
        interaction_id=taken.chain_key,
        result=taken.end.result,
        delivery=taken.door.delivery,
        run_delivery_id=taken.end.run_delivery_id,
        candidates=_about(taken.door),
        deferred_binding=taken.end.deferred_binding,
        follow_up=taken.end.follow_up,
    )


def _about(door: RunDoor) -> SubjectCandidates | None:
    """Whom the run of ``door`` is about."""
    return continuation_state(door.state_context).addressed_subjects()


async def _taken_down(store: InteractionStore, door: RunDoor) -> bool:
    """Whether the run of ``door`` was taken down before it ended, which is logged."""
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        taken_down = await store.run_killed(r, door.run_delivery_id)
    if taken_down:
        logger.info("run %s ended after it was taken down; nothing is delivered", door.run_delivery_id)
    return taken_down
