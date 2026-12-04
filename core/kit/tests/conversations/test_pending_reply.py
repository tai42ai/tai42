"""The shared pending-reply store.

Every test runs on ``fakeredis`` (with Lua) and, as an ``integration`` case, on a real Redis: set
``TAI42_KIT_REAL_REDIS_URL`` to any Redis. Without it the real leg skips visibly with the reason.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import ChannelDeliveryError, Correlation, CorrelationStore

from tai42_kit.clients.impl.redis import RedisConnect
from tai42_kit.conversations.pending_reply import (
    PendingReplyExistsError,
    RedisCorrelationStore,
    release_pending_reply_for,
    reply_lifetime_seconds,
    reserve_pending_reply,
    seconds_until,
    set_pending_reply,
)


def _in(seconds: float) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _correlation(interaction_id: str = "int-1", *, deadline: datetime | None = None) -> Correlation:
    return Correlation(
        callback_url="https://app.example/answers",
        interaction_id=interaction_id,
        ttl_deadline=deadline or _in(600),
    )


# --- deadlines ---------------------------------------------------------------


def test_seconds_until_rounds_up_and_goes_non_positive_once_spent() -> None:
    assert seconds_until(_in(10.2)) == 11
    assert seconds_until(_in(-5)) <= 0


def test_reply_lifetime_is_the_remaining_budget() -> None:
    assert reply_lifetime_seconds(_in(120)) in {120, 121}


@pytest.mark.parametrize("offset", [0, -30])
def test_reply_lifetime_refuses_a_spent_deadline(offset: float) -> None:
    with pytest.raises(ChannelDeliveryError, match="already passed"):
        reply_lifetime_seconds(_in(offset))


# --- set / reserve -------------------------------------------------------------


async def test_set_pending_reply_holds_a_free_key_only(redis: Any, key: str) -> None:
    assert await set_pending_reply(redis, key, "first", ttl_seconds=60) is True
    assert await set_pending_reply(redis, key, "second", ttl_seconds=60) is False

    assert await redis.get(key) in {"first", b"first"}
    assert 0 < await redis.ttl(key) <= 60


async def test_reserve_pending_reply_holds_the_key_until_the_deadline(redis: Any, key: str) -> None:
    await reserve_pending_reply(redis, key, "record", deadline=_in(300))

    assert await redis.get(key) in {"record", b"record"}
    assert 298 <= await redis.ttl(key) <= 301


async def test_reserve_pending_reply_refuses_a_held_key(redis: Any, key: str) -> None:
    await reserve_pending_reply(redis, key, "first", deadline=_in(300))

    with pytest.raises(PendingReplyExistsError, match="already pending"):
        await reserve_pending_reply(redis, key, "second", deadline=_in(300))

    assert await redis.get(key) in {"first", b"first"}


async def test_reserve_pending_reply_refuses_a_spent_deadline_and_writes_nothing(redis: Any, key: str) -> None:
    with pytest.raises(ChannelDeliveryError, match="already passed"):
        await reserve_pending_reply(redis, key, "record", deadline=_in(-1))

    assert await redis.get(key) is None


def test_pending_reply_exists_is_a_non_retryable_delivery_error() -> None:
    error = PendingReplyExistsError("held")
    assert isinstance(error, ChannelDeliveryError)
    assert error.retryable is False


# --- release-for ---------------------------------------------------------------


async def test_release_for_drops_the_record_held_for_that_interaction(redis: Any, key: str) -> None:
    await redis.set(key, _correlation("int-1").model_dump_json())

    assert await release_pending_reply_for(redis, key, "int-1") is True
    assert await redis.get(key) is None


async def test_release_for_leaves_another_interactions_record(redis: Any, key: str) -> None:
    held = _correlation("int-2").model_dump_json()
    await redis.set(key, held)

    assert await release_pending_reply_for(redis, key, "int-1") is False
    assert await redis.get(key) in {held, held.encode()}


async def test_release_for_a_free_key_is_a_no_op(redis: Any, key: str) -> None:
    assert await release_pending_reply_for(redis, key, "int-1") is False


# --- RedisCorrelationStore -------------------------------------------------------


def test_the_store_is_the_contract_correlation_store(connect: RedisConnect) -> None:
    assert isinstance(RedisCorrelationStore("p:", connect), CorrelationStore)


async def test_store_round_trips_the_correlation_under_its_prefix(redis: Any, connect: RedisConnect) -> None:
    prefix = f"test:pending-reply:{uuid.uuid4().hex}:"
    store = RedisCorrelationStore(prefix, connect)
    entry = _correlation("int-7")

    assert await store.set_correlation("k", entry, ttl_seconds=60) is True
    assert await store.set_correlation("k", _correlation("int-8"), ttl_seconds=60) is False
    assert await store.get_correlation("k") == entry
    assert 0 < await redis.ttl(f"{prefix}k") <= 60

    await store.release_correlation("k")
    assert await store.get_correlation("k") is None
    await store.release_correlation("k")  # idempotent


async def test_store_reserve_holds_until_the_entry_deadline_and_refuses_a_second(
    redis: Any, connect: RedisConnect
) -> None:
    prefix = f"test:pending-reply:{uuid.uuid4().hex}:"
    store = RedisCorrelationStore(prefix, connect)

    await store.reserve("k", _correlation("int-1", deadline=_in(200)))
    with pytest.raises(PendingReplyExistsError):
        await store.reserve("k", _correlation("int-2"))

    assert 198 <= await redis.ttl(f"{prefix}k") <= 201
    stored = await store.get_correlation("k")
    assert stored is not None
    assert stored.interaction_id == "int-1"
    await redis.delete(f"{prefix}k")


async def test_store_reserve_refuses_a_spent_deadline(connect: RedisConnect) -> None:
    store = RedisCorrelationStore(f"test:pending-reply:{uuid.uuid4().hex}:", connect)

    with pytest.raises(ChannelDeliveryError, match="already passed"):
        await store.reserve("k", _correlation(deadline=_in(-1)))
    assert await store.get_correlation("k") is None


async def test_store_release_for_compares_the_interaction(connect: RedisConnect) -> None:
    store = RedisCorrelationStore(f"test:pending-reply:{uuid.uuid4().hex}:", connect)
    await store.reserve("k", _correlation("int-1"))

    assert await store.release_for("k", "int-2") is False
    assert await store.get_correlation("k") is not None
    assert await store.release_for("k", "int-1") is True
    assert await store.get_correlation("k") is None
