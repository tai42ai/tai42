"""The inbound webhook delivery claim.

Every test runs on ``fakeredis`` and, as an ``integration`` case, on a real Redis: set
``TAI42_KIT_REAL_REDIS_URL`` to any Redis. Without it the real leg skips visibly with the reason.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tai42_kit.clients.impl.redis import RedisConnect
from tai42_kit.conversations.inbound_claim import claim_inbound_delivery


async def test_a_claim_is_held_once_and_kept_when_the_body_returns(redis: Any, connect: RedisConnect, key: str) -> None:
    async with claim_inbound_delivery(connect, key, ttl_seconds=900) as claimed:
        assert claimed is True
    async with claim_inbound_delivery(connect, key, ttl_seconds=900) as again:
        assert again is False

    assert 0 < await redis.ttl(key) <= 900


async def test_a_claim_is_dropped_when_the_body_raises(redis: Any, connect: RedisConnect, key: str) -> None:
    async def process_and_fail() -> None:
        async with claim_inbound_delivery(connect, key, ttl_seconds=900) as claimed:
            assert claimed is True
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await process_and_fail()

    assert await redis.get(key) is None
    async with claim_inbound_delivery(connect, key, ttl_seconds=900) as retried:
        assert retried is True


async def test_an_unclaimed_body_that_raises_leaves_the_holders_claim(
    redis: Any, connect: RedisConnect, key: str
) -> None:
    await redis.set(key, "1")

    async def skip_and_fail() -> None:
        async with claim_inbound_delivery(connect, key, ttl_seconds=900) as claimed:
            assert claimed is False
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await skip_and_fail()

    assert await redis.get(key) in {"1", b"1"}


async def test_two_overlapping_deliveries_hold_one_claim(connect: RedisConnect, key: str) -> None:
    gate = asyncio.Event()
    ran: list[bool] = []

    async def deliver() -> None:
        async with claim_inbound_delivery(connect, key, ttl_seconds=900) as claimed:
            ran.append(claimed)
            if claimed:
                await gate.wait()

    async def open_gate() -> None:
        for _ in range(20):
            await asyncio.sleep(0)
        gate.set()

    await asyncio.gather(deliver(), deliver(), open_gate())

    assert sorted(ran) == [False, True]
