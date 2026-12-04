"""The published-Flow id cache kept under ``(waba_id, flow_identity)``."""

from __future__ import annotations

import pytest

from tai42_channel_whatsapp.published_flows import cache_flow_id, get_cached_flow_id

from .conftest import FakeRedis

pytestmark = pytest.mark.usefixtures("whatsapp_env")


async def test_flow_id_cache_round_trip_has_no_ttl(fake_redis: FakeRedis):
    assert await get_cached_flow_id("WABA-1", "hash-abc") is None

    await cache_flow_id("WABA-1", "hash-abc", "flow-77")

    assert await get_cached_flow_id("WABA-1", "hash-abc") == "flow-77"
    key = "channel:whatsapp:flow:WABA-1:hash-abc"
    assert key in fake_redis.store
    assert key not in fake_redis.ttls  # a published Flow persists on Meta — no TTL
