"""The correlated-reply side of the ``stub_working`` channel: its correlation store and probe records.

On the stub's medium a reply names the question it answers, so a question's correlation key is
its interaction id. ``stub_working`` reserves one on every ask it delivers and records the ask on a
probe list; ``e2e_channel_inbound_answer`` hands a reply on that key to the shared inbound-answer
ladder, the way a real channel's inbound door does.

Side-effect free on import: it registers no channel and no tool, so both the channel module and
the probe tools import it.
"""

from __future__ import annotations

from collections.abc import Awaitable
from contextlib import AbstractAsyncContextManager
from typing import cast

from pydantic_settings import SettingsConfigDict
from redis.asyncio import Redis
from tai42_kit.clients import RedisConnectionSettings, client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.conversations.pending_reply import RedisCorrelationStore


class ProbeRedisSettings(RedisConnectionSettings):
    """The harness probe Redis, named by ``E2E_PROBE_REDIS_URL``."""

    model_config = SettingsConfigDict(env_prefix="E2E_PROBE_")


def _connect() -> AbstractAsyncContextManager[Redis]:
    return client_ctx(RedisClient, ProbeRedisSettings())


stub_correlation_store = RedisCorrelationStore("e2e:stub_correlation:", _connect)


def asked_record_key(recipient: str) -> str:
    """The probe list each ask delivered to ``recipient`` is recorded onto, in delivery order."""
    return f"e2e:rec:stub_asked:{recipient}"


async def record_asked(recipient: str, record: str) -> None:
    """Append ``record`` to ``recipient``'s ask list."""
    async with _connect() as client:
        await cast(Awaitable[int], client.rpush(asked_record_key(recipient), record))
