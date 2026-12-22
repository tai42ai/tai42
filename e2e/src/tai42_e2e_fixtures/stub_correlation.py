"""The correlated-reply side of the ``stub_working`` channel: its correlation store and probe records.

On the stub's medium a reply names the question it answers, so a question's correlation key is
its interaction id. ``stub_working`` reserves one on every ask it delivers and records the ask on a
probe list; ``e2e_channel_inbound_answer`` hands a reply on that key to the shared inbound-answer
ladder, the way a real channel's inbound door does.

Side-effect free on import: it registers no channel and no tool, so both the channel module and
the probe tools import it.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any

from redis.asyncio import Redis
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.conversations.pending_reply import RedisCorrelationStore

from tai42_e2e_fixtures.probe_record import ProbeRedisSettings, push_probe_record


def _connect() -> AbstractAsyncContextManager[Redis]:
    return client_ctx(RedisClient, ProbeRedisSettings())


stub_correlation_store = RedisCorrelationStore("e2e:stub_correlation:", _connect)


async def record_asked(recipient: str, record: dict[str, Any]) -> None:
    """Append ``record`` to ``recipient``'s ask list ``stub_asked:{recipient}``, in delivery order."""
    await push_probe_record(f"stub_asked:{recipient}", record)
