"""The harness probe store a fixture records to for a test to read back: one JSON value pushed onto its lists, and
a list read back whole.

Side-effect free on import: a stub channel records through it without importing the probe tools package, whose tool
registrations a stack that loads the channel may not carry.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable
from typing import Any, cast

from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings, client_ctx
from tai42_kit.clients.impl.redis import RedisClient


class ProbeRedisSettings(RedisConnectionSettings):
    """The harness probe store, at ``E2E_PROBE_REDIS_URL``."""

    model_config = SettingsConfigDict(env_prefix="E2E_PROBE_")


async def push_probe_record(key: str, record: dict[str, Any]) -> None:
    """Push ``record`` as JSON onto the probe list ``e2e:rec:{key}``, where the harness reads it as ``key``."""
    async with client_ctx(RedisClient, ProbeRedisSettings()) as client:
        await cast(Awaitable[int], client.rpush(f"e2e:rec:{key}", json.dumps(record)))


async def read_probe_records(key: str) -> list[dict[str, Any]]:
    """Every record pushed under ``key``, oldest first."""
    async with client_ctx(RedisClient, ProbeRedisSettings()) as client:
        raw = await cast(Awaitable[list[bytes | str]], client.lrange(f"e2e:rec:{key}", 0, -1))
    return [json.loads(item) for item in raw]


__all__ = ["ProbeRedisSettings", "push_probe_record", "read_probe_records"]
