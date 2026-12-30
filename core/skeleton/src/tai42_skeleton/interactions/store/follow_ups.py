"""The claim of a run's follow-up: one mark per ended run, so what follows the run starts once."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import cast

from redis.asyncio import Redis

from .keys import _StoreKeys


class _StoreFollowUps(_StoreKeys):
    """The claim of what follows a run's end."""

    async def claim_follow_up(self, r: Redis, completion_id: str, ttl_seconds: int) -> bool:
        """Mark the follow-up of ``completion_id`` started for ``ttl_seconds``; ``False`` where it already is."""
        marked = r.set(self.follow_up_claim_key(completion_id), "1", nx=True, ex=ttl_seconds)
        return bool(await cast("Awaitable[bool | None]", marked))
