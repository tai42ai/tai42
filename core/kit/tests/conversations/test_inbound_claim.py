"""The inbound-delivery lease: claim before the work, mark ``done`` on success, release on failure."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import fakeredis
import pytest

from tai42_kit.conversations.inbound_claim import (
    DeliveryClaim,
    DeliveryInFlightError,
    DeliveryLeaseLapsedError,
    claim_inbound_delivery,
    complete_inbound_delivery,
    release_inbound_delivery,
    settle_inbound_delivery,
)
from tai42_kit.time_testing import wait_reached

KEY = "test:inbound:delivery-1"
WINDOW = 3_600


@pytest.fixture
async def redis() -> AsyncIterator[Any]:
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


def _opener(redis: Any) -> Any:
    @contextlib.asynccontextmanager
    async def open_redis() -> AsyncIterator[Any]:
        yield redis

    return open_redis


async def test_a_fresh_claim_holds_the_key_under_its_token_for_the_lease(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY, lease_seconds=30)
    assert isinstance(claim, DeliveryClaim)
    assert claim.key == KEY
    assert await redis.get(KEY) == claim.token
    assert 0 < await redis.ttl(KEY) <= 30


async def test_two_claims_never_share_a_token(redis: Any) -> None:
    first = await claim_inbound_delivery(redis, KEY)
    assert first is not None
    await release_inbound_delivery(redis, first)
    second = await claim_inbound_delivery(redis, KEY)
    assert second is not None
    assert second.token != first.token


async def test_a_claim_on_a_live_lease_raises_in_flight(redis: Any) -> None:
    await claim_inbound_delivery(redis, KEY)
    with pytest.raises(DeliveryInFlightError, match=KEY):
        await claim_inbound_delivery(redis, KEY)


async def test_a_claim_on_a_done_delivery_answers_none(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    await complete_inbound_delivery(redis, claim, window_seconds=WINDOW)
    assert await claim_inbound_delivery(redis, KEY) is None


async def test_complete_marks_the_delivery_done_for_the_window(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY, lease_seconds=30)
    assert claim is not None
    await complete_inbound_delivery(redis, claim, window_seconds=WINDOW)
    assert await redis.get(KEY) == "done"
    assert 30 < await redis.ttl(KEY) <= WINDOW


async def test_complete_after_the_lease_expired_raises_lapsed(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    await redis.delete(KEY)
    with pytest.raises(DeliveryLeaseLapsedError, match=KEY):
        await complete_inbound_delivery(redis, claim, window_seconds=WINDOW)
    assert await redis.get(KEY) is None


async def test_complete_after_another_delivery_took_the_lease_raises_lapsed(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    await redis.delete(KEY)
    other = await claim_inbound_delivery(redis, KEY)
    assert other is not None
    with pytest.raises(DeliveryLeaseLapsedError):
        await complete_inbound_delivery(redis, claim, window_seconds=WINDOW)
    assert await redis.get(KEY) == other.token


async def test_release_frees_the_key_for_a_redelivery(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    await release_inbound_delivery(redis, claim)
    assert await redis.get(KEY) is None
    assert await claim_inbound_delivery(redis, KEY) is not None


async def test_release_leaves_another_deliverys_lease(redis: Any, caplog: pytest.LogCaptureFixture) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    await redis.delete(KEY)
    other = await claim_inbound_delivery(redis, KEY)
    assert other is not None
    await release_inbound_delivery(redis, claim)
    assert await redis.get(KEY) == other.token
    assert any(record.levelname == "WARNING" and KEY in record.getMessage() for record in caplog.records)


async def test_release_leaves_a_done_marker(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    await complete_inbound_delivery(redis, claim, window_seconds=WINDOW)
    await release_inbound_delivery(redis, claim)
    assert await redis.get(KEY) == "done"


async def test_a_lease_that_is_not_positive_is_refused(redis: Any) -> None:
    with pytest.raises(ValueError, match="lease"):
        await claim_inbound_delivery(redis, KEY, lease_seconds=0)
    assert await redis.get(KEY) is None


async def test_a_window_that_is_not_positive_is_refused(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    with pytest.raises(ValueError, match="window"):
        await complete_inbound_delivery(redis, claim, window_seconds=0)
    assert await redis.get(KEY) == claim.token


async def test_settle_completes_the_delivery_on_return(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    async with settle_inbound_delivery(_opener(redis), claim, window_seconds=WINDOW):
        assert await redis.get(KEY) == claim.token
    assert await redis.get(KEY) == "done"


async def test_settle_releases_the_delivery_and_reraises_on_failure(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    with pytest.raises(RuntimeError, match="boom"):
        async with settle_inbound_delivery(_opener(redis), claim, window_seconds=WINDOW):
            raise RuntimeError("boom")
    assert await redis.get(KEY) is None


async def test_settle_releases_the_delivery_on_cancellation(redis: Any) -> None:
    claim = await claim_inbound_delivery(redis, KEY)
    assert claim is not None
    entered = asyncio.Event()

    async def handle() -> None:
        async with settle_inbound_delivery(_opener(redis), claim, window_seconds=WINDOW):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(handle())
    await wait_reached(entered, "the handler's entry")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await redis.get(KEY) is None
