"""Redis text: a reply, or a key's stored value, as text whichever way its client is set to decode."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from redis.asyncio import Redis


def redis_text(value: bytes | bytearray | str) -> str:
    """``value`` as text: a client that decodes its replies gives it as it is, any other as UTF-8 bytes."""
    return value.decode() if isinstance(value, (bytes, bytearray)) else value


async def redis_key_text(client: Redis, key: str) -> str | None:
    """The text stored under ``key``, or ``None`` when the key is absent."""
    raw = await client.get(key)
    return None if raw is None else redis_text(raw)
