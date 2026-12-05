"""The owed channel settle's record and the delivery's exit mark it is completed against.

An end before the deadline writes the settle-due record in its own MULTI; the delivery marks its exit.
Whoever completes the settle reads the record, then the mark, and clears the record once the channel
accepted the call. Both lapse at the question's deadline, past which nothing is owed.
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import cast

from redis.asyncio import Redis

from . import serde
from .keys import _StoreKeys
from .records import SettleDue, decode_settle_due


class _StoreSettleDues(_StoreKeys):
    """The settle-due record's read and clear, and the delivery's exit mark."""

    async def mark_delivery_over(self, r: Redis, interaction_id: str, timeout_at_ms: int) -> None:
        """Mark ``interaction_id``'s channel delivery over, until the question's deadline ``timeout_at_ms``."""
        await r.set(self.delivery_over_key(interaction_id), "1", pxat=timeout_at_ms)

    async def delivery_over(self, r: Redis, interaction_id: str) -> bool:
        """Whether ``interaction_id``'s channel delivery has marked its exit."""
        return await r.get(self.delivery_over_key(interaction_id)) is not None

    async def read_settle_due(self, r: Redis, interaction_id: str) -> SettleDue | None:
        """The settle ``interaction_id``'s end owes its delivering channel; ``None`` when nothing is owed."""
        raw = await cast("Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.settle_due_key(interaction_id)))
        if not raw:
            return None
        return decode_settle_due(interaction_id, {serde.as_str(k): serde.as_str(v) for k, v in raw.items()})

    async def clear_settle_due(self, r: Redis, interaction_id: str) -> None:
        """Delete the settle-due record and its index member in one step; a no-op on a record already cleared."""
        pipe = r.pipeline()
        pipe.delete(self.settle_due_key(interaction_id))
        pipe.zrem(self.settle_due_index_key, interaction_id)
        await pipe.execute()
