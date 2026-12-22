"""The delivery of a run's own end to the door it was started at, by work that is another run's.

A run that waited for another's end goes on where that end is delivered, and its own end is its own door's: delivered
through the platform's one ladder (:mod:`~tai42_skeleton.interactions.delivery_ladder`) under the id of the run it is
the end of, about whom that run's door says.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.interactions import RunDoor, RunEnd, RunFailed, RunIdentityUnboundError, deferred_binding_scope
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.continuation_frame import continuation_state
from tai42_skeleton.interactions.delivery_ladder import deliver_run_outcome, end_unbound_park
from tai42_skeleton.interactions.run_end import take_run_end
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.interactions.waiter_doors import waiter_door

logger = logging.getLogger(__name__)

__all__ = ["deliver_run_end"]


async def deliver_run_end(end: Any, chain_key: str, *, refusal: RunIdentityUnboundError | None = None) -> None:
    """Deliver ``end`` to the door held under ``chain_key`` through the ladder, under the run it names, else the door's.

    A bare value is the end of the door's run and has its deferred state binding applied, but one that names another
    run, held where the door's run answered that run's question. An end that names its run is settled whole. With no
    door held the end has nowhere to go: it is logged and dropped. An end of a run taken down meanwhile is delivered
    nothing. A failure of the delivery propagates. Called in the waiting run's own frame
    (:func:`~tai42_skeleton.interactions.waiter_frame.waiter_frame`).

    ``refusal``: the run ended since its own identity was refused as it was woken. It ends as any park whose identity
    cannot be bound (:func:`~tai42_skeleton.interactions.delivery_ladder.end_unbound_park`): nothing is fired to its
    address and none of its state updates is made.
    """
    door = await waiter_door(chain_key)
    named = end.run_delivery_id if isinstance(end, (RunEnd, RunFailed)) else None
    if door is None:
        logger.error(
            "run %s, which waited on %s, ended with no door held for it; its outcome is dropped untaken",
            named,
            chain_key,
        )
        return
    store = InteractionStore(interactions_settings().key_prefix)
    candidates = continuation_state(door.state_context).addressed_subjects()
    if refusal is not None:
        if not await _taken_down(store, door):
            await end_unbound_park(
                store,
                interaction_id=chain_key,
                refusal=refusal,
                run_delivery_id=named or door.run_delivery_id,
                candidates=candidates,
            )
        return
    deferred = door.deferred_binding
    if deferred is not None and deferred.run_delivery_id != door.run_delivery_id:
        deferred = None
    # The binding is applied over the end here: it is not in force for what the delivery starts.
    with deferred_binding_scope(None):
        taken = await take_run_end(end, run_delivery_id=door.run_delivery_id, stages=None, deferred_binding=deferred)
        if await _taken_down(store, door):
            return
        await deliver_run_outcome(
            store,
            interaction_id=chain_key,
            result=taken.result,
            delivery=door.delivery,
            run_delivery_id=taken.run_delivery_id,
            candidates=candidates,
            deferred_binding=taken.deferred_binding,
        )


async def _taken_down(store: InteractionStore, door: RunDoor) -> bool:
    """Whether the run of ``door`` was taken down before it ended, which is logged."""
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        taken_down = await store.run_killed(r, door.run_delivery_id)
    if taken_down:
        logger.info("run %s ended after it was taken down; nothing is delivered", door.run_delivery_id)
    return taken_down
