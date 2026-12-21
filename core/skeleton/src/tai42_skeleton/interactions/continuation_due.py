"""What a resume does with its park's continuation-due record: the ticket its delivery stands on.

The record stands from the answer until the end it brought is recorded and delivered. A delivery with no live receiver
is made only while it stands, and clears it after; a live receiver's is ended once that receiver is served, or made due
at once where its drive raised; a drive with no receiver that raises leaves it at the backoff of the reaper's claim; a
resume a live drive turned away keeps it, its deadline moved.
"""

from __future__ import annotations

import logging

from tai42_contract.states import StateContext
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.park_turn_writes import finish_turn_writes_unmade, held_turn
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore

logger = logging.getLogger(__name__)

__all__ = ["clear_due", "leave_to_live_drive", "make_due_now", "ticket_stands"]


async def ticket_stands(
    store: InteractionStore, interaction_id: str, run_delivery_id: str | None, park_context: StateContext | None
) -> bool:
    """Whether the resume's continuation-due ticket still stands; logs at INFO when it is gone.

    The kill seam revokes the ticket of every park of a run it takes down, so a receiver-less resume
    that was already driving when the kill landed reads it gone and delivers nothing. When the run's
    taken-down mark stands, what the drive held under the park turn is finished unmade
    (:func:`finish_turn_writes_unmade`): the run ends without a reply. A ticket gone with no such mark
    was cleared by another drive of the same resume, whose reply settles the turn.
    """
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        stands = await store.continuation_due_present(r, interaction_id)
        taken_down = not stands and run_delivery_id is not None and await store.run_killed(r, run_delivery_id)
    if taken_down:
        logger.info(
            "interaction %s resumed to a terminal after its run was taken down; nothing is delivered", interaction_id
        )
        await finish_turn_writes_unmade(held_turn(park_context))
    elif not stands:
        logger.info(
            "interaction %s resumed to a terminal whose continuation-due ticket is gone; nothing is delivered",
            interaction_id,
        )
    return stands


async def clear_due(store: InteractionStore, interaction_id: str) -> None:
    """Clear the durable continuation-due record for a resolved resume.

    Opens its own client — a detached drive outlives the resolving door's connection.
    """
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        await store.clear_continuation_due(r, interaction_id)


async def make_due_now(store: InteractionStore, interaction_id: str) -> None:
    """Make a live receiver's resume record due at once: its drive raised, so the rest of its answer is still owed."""
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        await store.make_resume_due_now(r, interaction_id)


async def leave_to_live_drive(store: InteractionStore, interaction_id: str, run_delivery_id: str | None) -> None:
    """A live drive turned a resume away: its record stands, its deadline one horizon on."""
    logger.info("interaction %s: a live drive turned its resume away; its deadline moves", interaction_id)
    settings = interactions_settings()
    async with client_ctx(RedisClient, settings.redis) as r:
        await store.mark_resume_drive_alive(r, interaction_id, run_delivery_id, settings.idle_ttl_seconds)
