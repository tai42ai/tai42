"""The schedule hashes in Redis: the one key scan that finds them, each by the schedule name its key carries."""

from __future__ import annotations

from typing import Any

from tai42_kit.clients.redis_text import redis_text

from tai42_backend_arq.settings import arq_settings


async def read_schedule_hashes(redis: Any) -> dict[str, dict[bytes, bytes]]:
    """Each schedule hash a key scan finds, by schedule name; one emptied between the scan and its read is left out."""
    settings = arq_settings()
    hashes: dict[str, dict[bytes, bytes]] = {}
    keys = [key async for key in redis.scan_iter(match=settings.arq_schedule_pattern.encode())]
    for key in keys:
        raw = redis_text(key)
        data = await redis.hgetall(raw)
        if data:
            hashes[raw.removeprefix(settings.arq_schedule_hash)] = data
    return hashes
