"""Which questions a waiting run is open on are its caller's to answer, read as the store has them now."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.interactions.store import InteractionStore

__all__ = ["caller_questions"]


async def caller_questions(interaction_ids: Sequence[str]) -> list[str]:
    """Those of ``interaction_ids`` that are open and asked of the caller, in the order given.

    None where the interactions store is unconfigured.
    """
    if not interaction_ids or not interactions_store_configured():
        return []
    settings = interactions_settings()
    async with client_ctx(RedisClient, settings.redis) as r:
        return await InteractionStore(settings.key_prefix).open_caller_questions(r, interaction_ids)
