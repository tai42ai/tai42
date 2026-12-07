"""The shared pending-reply store.

Every test runs on ``fakeredis`` (with Lua) and, as an ``integration`` case, on a real Redis: set
``TAI42_KIT_REAL_REDIS_URL`` to any Redis. Without it the real leg skips visibly with the reason.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import ChannelDeliveryError, Correlation, CorrelationStore
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording

from tai42_kit.clients.impl.redis import RedisConnect
from tai42_kit.conversations.pending_reply import (
    PendingReplyExistsError,
    RedisCorrelationStore,
    decode_correlation_record,
    encode_correlation_record,
    read_correlation_record,
    release_pending_reply_for,
    reply_lifetime_seconds,
    reserve_correlation_record,
    reserve_pending_reply,
    seconds_until,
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


# --- the stored record ------------------------------------------------------------


def test_record_holds_the_correlation_fields_beside_the_extras() -> None:
    wording = Wording.model_validate({"answer": {"rejected": "No: {reason}"}})
    entry = _correlation().model_copy(update={"on_mismatch": AnswerMismatchPolicy.BRIDGE, "wording": wording})

    raw = encode_correlation_record(entry, {"schema": {"type": "object"}, "rejections": 0})

    data = json.loads(raw)
    assert data["callback_url"] == entry.callback_url
    assert data["interaction_id"] == "int-1"
    assert data["ttl_deadline"] == entry.ttl_deadline.isoformat().replace("+00:00", "Z")
    assert data["on_mismatch"] == "bridge"
    assert data["wording"] == {"answer": {"rejected": "No: {reason}"}}
    decoded, extras = decode_correlation_record(raw)
    assert decoded == entry
    assert extras == {"schema": {"type": "object"}, "rejections": 0}


def test_record_without_wording_leaves_the_field_out() -> None:
    data = json.loads(encode_correlation_record(_correlation()))
    assert "wording" not in data
    assert decode_correlation_record(json.dumps(data))[0].wording is None


def test_an_extra_reusing_a_record_field_is_refused() -> None:
    with pytest.raises(ValueError, match="interaction_id"):
        encode_correlation_record(_correlation(), {"interaction_id": "other"})


# --- reserve ---------------------------------------------------------------------


async def test_reserve_correlation_record_holds_a_free_key_only(redis: Any, key: str) -> None:
    assert await reserve_correlation_record(redis, key, _correlation("int-1"), ttl_seconds=60) is True
    assert await reserve_correlation_record(redis, key, _correlation("int-2"), ttl_seconds=60) is False

    held = await read_correlation_record(redis, key)
    assert held is not None
    assert held.interaction_id == "int-1"
    assert 0 < await redis.ttl(key) <= 60


@pytest.mark.parametrize("ttl_seconds", [0, -5])
async def test_reserve_correlation_record_refuses_a_lifetime_that_never_expires(
    redis: Any, key: str, ttl_seconds: int
) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        await reserve_correlation_record(redis, key, _correlation(), ttl_seconds=ttl_seconds)
    assert await redis.get(key) is None


async def test_read_of_a_free_key_is_none(redis: Any, key: str) -> None:
    assert await read_correlation_record(redis, key) is None


async def test_reserve_pending_reply_holds_the_key_until_the_deadline(redis: Any, key: str) -> None:
    await reserve_pending_reply(redis, key, _correlation(deadline=_in(300)), extras={"question": "q"})

    held, extras = decode_correlation_record(await redis.get(key))
    assert held.interaction_id == "int-1"
    assert extras == {"question": "q"}
    assert 298 <= await redis.ttl(key) <= 301


async def test_reserve_pending_reply_refuses_a_held_key(redis: Any, key: str) -> None:
    await reserve_pending_reply(redis, key, _correlation("int-1"))

    with pytest.raises(PendingReplyExistsError, match="already pending"):
        await reserve_pending_reply(redis, key, _correlation("int-2"))

    held = await read_correlation_record(redis, key)
    assert held is not None
    assert held.interaction_id == "int-1"


async def test_reserve_pending_reply_refuses_a_spent_deadline_and_writes_nothing(redis: Any, key: str) -> None:
    with pytest.raises(ChannelDeliveryError, match="already passed"):
        await reserve_pending_reply(redis, key, _correlation(deadline=_in(-1)))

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
