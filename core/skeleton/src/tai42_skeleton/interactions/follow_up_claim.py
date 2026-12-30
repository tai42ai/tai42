"""The claim of what follows a run's end, made by the follow-up as it starts."""

from __future__ import annotations

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.authorization import redelivery_horizon_seconds
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore

__all__ = ["claim_follow_up"]


async def claim_follow_up(completion_id: str) -> bool:
    """Claim the start of what follows the run's end ``completion_id``: ``True`` for the first claim alone.

    The claim stands for the redelivery horizon, past which no end is delivered again.
    """
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        return await store.claim_follow_up(r, completion_id, redelivery_horizon_seconds())
