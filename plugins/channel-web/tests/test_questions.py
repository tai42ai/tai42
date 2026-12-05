"""Pending-question records — reserve/peek/claim/release."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import pytest

from tai42_channel_web.store.questions import (
    QuestionRecord,
    claim_question,
    peek_question,
    release_question,
    reserve_question,
)

from .conftest import CALLBACK, IDENTITY, VISITOR_ID, FakeRedis, _deadline

pytestmark = pytest.mark.usefixtures("web_env")

_QUESTION_KEY = "channel:web:question:int-1"


async def test_reserve_sets_record_with_remaining_ttl(fake_redis: FakeRedis):
    before = datetime.now(UTC)
    timeout_at = _deadline(120)
    record = QuestionRecord(
        callback_url=CALLBACK, identity=IDENTITY, address=VISITOR_ID, timeout_at=timeout_at, sensitive=False
    )
    await reserve_question("int-1", record)
    after = datetime.now(UTC)

    stored = json.loads(fake_redis.store[_QUESTION_KEY])
    assert stored == {
        "callback_url": CALLBACK,
        "identity": IDENTITY,
        "address": VISITOR_ID,
        "timeout_at": timeout_at.astimezone(UTC).isoformat(),
        "sensitive": False,
        "restores": 0,
    }
    ttl = fake_redis.ttls[_QUESTION_KEY]
    assert math.ceil((timeout_at - after).total_seconds()) <= ttl <= math.ceil((timeout_at - before).total_seconds())


async def test_reserve_past_deadline_raises_and_stores_nothing(fake_redis: FakeRedis):
    from tai42_contract.channels import ChannelDeliveryError

    record = QuestionRecord(
        callback_url=CALLBACK, identity=IDENTITY, address=VISITOR_ID, timeout_at=_deadline(-1), sensitive=False
    )
    with pytest.raises(ChannelDeliveryError, match="already passed"):
        await reserve_question("int-1", record)
    assert _QUESTION_KEY not in fake_redis.store


async def test_peek_reads_without_claiming(fake_redis: FakeRedis):
    record = QuestionRecord(
        callback_url=CALLBACK, identity=IDENTITY, address=VISITOR_ID, timeout_at=_deadline(), sensitive=False
    )
    await reserve_question("int-1", record)

    assert await peek_question("int-1") == record
    # Still claimable: the ownership check must not consume the record.
    assert await claim_question("int-1") == record


@pytest.mark.parametrize("sensitive", [True, False])
async def test_a_record_round_trips_whether_its_answer_is_sensitive(fake_redis: FakeRedis, sensitive: bool):
    record = QuestionRecord(
        callback_url=CALLBACK, identity=IDENTITY, address=VISITOR_ID, timeout_at=_deadline(), sensitive=sensitive
    )
    await reserve_question("int-1", record)

    assert json.loads(fake_redis.store[_QUESTION_KEY])["sensitive"] is sensitive
    claimed = await claim_question("int-1")
    assert claimed is not None
    assert claimed.sensitive is sensitive


async def test_a_record_with_no_forward_target_round_trips(fake_redis: FakeRedis):
    record = QuestionRecord(
        callback_url=None, identity=IDENTITY, address=VISITOR_ID, timeout_at=_deadline(), sensitive=False
    )
    await reserve_question("int-1", record)

    assert json.loads(fake_redis.store[_QUESTION_KEY])["callback_url"] is None
    assert await claim_question("int-1") == record


async def test_peek_unknown_question_is_none(fake_redis: FakeRedis):
    assert await peek_question("int-nope") is None


async def test_claim_is_atomic_getdel(fake_redis: FakeRedis):
    record = QuestionRecord(
        callback_url=CALLBACK, identity=IDENTITY, address=VISITOR_ID, timeout_at=_deadline(), sensitive=False
    )
    await reserve_question("int-1", record)

    assert await claim_question("int-1") == record
    assert await claim_question("int-1") is None


async def test_release_drops_the_reservation(fake_redis: FakeRedis):
    record = QuestionRecord(
        callback_url=CALLBACK, identity=IDENTITY, address=VISITOR_ID, timeout_at=_deadline(), sensitive=False
    )
    await reserve_question("int-1", record)
    await release_question("int-1")
    assert await claim_question("int-1") is None
