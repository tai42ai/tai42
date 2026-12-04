"""The shared correlation record: its stored shape, its NX reservation and its lifetime."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import fakeredis
import pytest
from tai42_contract.channels import ChannelDeliveryError, Correlation
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording

from tai42_kit.conversations.correlation_record import (
    correlation_lifetime_seconds,
    decode_correlation_record,
    encode_correlation_record,
    read_correlation_record,
    remaining_lifetime_seconds,
    reserve_correlation_record,
)

_CALLBACK = "https://example.test/api/interactions/callback/tkt"


@pytest.fixture(params=["str", "bytes"])
async def redis(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    client = fakeredis.FakeAsyncRedis(decode_responses=request.param == "str")
    try:
        yield client
    finally:
        await client.aclose()


def _entry(*, wording: Wording | None = None, seconds: float = 300) -> Correlation:
    return Correlation(
        callback_url=_CALLBACK,
        interaction_id="int-1",
        ttl_deadline=datetime.now(UTC) + timedelta(seconds=seconds),
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
        wording=wording,
    )


def test_remaining_lifetime_rounds_up_and_goes_non_positive_once_passed() -> None:
    assert remaining_lifetime_seconds(datetime.now(UTC) + timedelta(seconds=9.2)) == 10
    assert remaining_lifetime_seconds(datetime.now(UTC) - timedelta(seconds=1)) <= 0


def test_correlation_lifetime_refuses_a_passed_deadline() -> None:
    assert correlation_lifetime_seconds(datetime.now(UTC) + timedelta(seconds=60)) in (60, 61)
    with pytest.raises(ChannelDeliveryError, match="has already passed"):
        correlation_lifetime_seconds(datetime.now(UTC) - timedelta(seconds=1))


def test_record_holds_the_correlation_fields_beside_the_extras() -> None:
    wording = Wording.model_validate({"answer": {"rejected": "No: {reason}"}})
    entry = _entry(wording=wording)

    raw = encode_correlation_record(entry, {"schema": {"type": "object"}, "rejections": 0})

    data = json.loads(raw)
    assert data["callback_url"] == _CALLBACK
    assert data["interaction_id"] == "int-1"
    assert data["ttl_deadline"] == entry.ttl_deadline.isoformat().replace("+00:00", "Z")
    assert data["on_mismatch"] == "bridge"
    assert data["wording"] == {"answer": {"rejected": "No: {reason}"}}
    decoded, extras = decode_correlation_record(raw)
    assert decoded == entry
    assert extras == {"schema": {"type": "object"}, "rejections": 0}


def test_record_without_wording_leaves_the_field_out() -> None:
    data = json.loads(encode_correlation_record(_entry()))
    assert "wording" not in data
    assert decode_correlation_record(json.dumps(data))[0].wording is None


def test_an_extra_reusing_a_record_field_is_refused() -> None:
    with pytest.raises(ValueError, match="interaction_id"):
        encode_correlation_record(_entry(), {"interaction_id": "other"})


async def test_reserve_is_nx_and_expires_with_the_given_lifetime(redis: Any) -> None:
    assert await reserve_correlation_record(redis, "k", _entry(), ttl_seconds=60) is True
    other = _entry().model_copy(update={"interaction_id": "int-2"})
    assert await reserve_correlation_record(redis, "k", other, ttl_seconds=60) is False

    held = await read_correlation_record(redis, "k")
    assert held is not None
    assert held.interaction_id == "int-1"
    assert 0 < await redis.ttl("k") <= 60


@pytest.mark.parametrize("ttl_seconds", [0, -5])
async def test_reserve_refuses_a_lifetime_that_never_expires(redis: Any, ttl_seconds: int) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        await reserve_correlation_record(redis, "k", _entry(), ttl_seconds=ttl_seconds)
    assert await redis.get("k") is None


async def test_read_of_a_free_key_is_none(redis: Any) -> None:
    assert await read_correlation_record(redis, "free") is None
