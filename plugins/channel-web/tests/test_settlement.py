"""A question's end meeting its record — the restore after a lost claim and the platform's settle.

The restore puts the record back with its remaining TTL and one more restore counted, then reads the end
the settle left: an end found settles the card with one frame; past the deadline nothing is written; its own
record met by a re-sent batch counts as put back; another record standing under the id, or an end mark
holding no settlement end, raises.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from tai42_contract.channels import SettlementEnd

from tai42_channel_web.settings import web_settings
from tai42_channel_web.store import settlement as settlement_module
from tai42_channel_web.store.questions import QuestionRecord, claim_question, question_end_key, reserve_question
from tai42_channel_web.store.settlement import restore_question, settle_question
from tai42_channel_web.store.transcript import append_message

from .conftest import CALLBACK, IDENTITY, TRANSCRIPT_KEY, VISITOR_ID, FakeRedis, _deadline, _set_own

pytestmark = pytest.mark.usefixtures("web_env")

_QUESTION_KEY = "channel:web:question:int-1"


def _record(seconds: float = 600) -> QuestionRecord:
    return QuestionRecord(
        callback_url=CALLBACK, identity=IDENTITY, address=VISITOR_ID, timeout_at=_deadline(seconds), sensitive=False
    )


def _settled_frames(fake: FakeRedis) -> list[dict]:
    return [
        json.loads(fields["data"])
        for _, fields in fake.streams.get(TRANSCRIPT_KEY, [])
        if fields["event"] == "chat.settled"
    ]


async def _claimed(record: QuestionRecord) -> QuestionRecord:
    """``record`` reserved, then claimed by an answer."""
    await reserve_question("int-1", record)
    claimed = await claim_question("int-1")
    assert claimed is not None
    return claimed


async def test_a_restore_with_no_end_puts_the_record_back_counted_with_its_remaining_ttl(fake_redis: FakeRedis):
    claimed = await _claimed(_record(600))

    assert await restore_question("int-1", claimed, web_settings()) == "restored"

    assert fake_redis.ttls[_QUESTION_KEY] <= 600
    assert await claim_question("int-1") == replace(claimed, restores=1)
    assert _settled_frames(fake_redis) == []


@pytest.mark.parametrize("end", ["answered", "withdrawn"])
async def test_a_restore_after_a_settle_that_found_nothing_held_settles_the_card_with_its_end(
    fake_redis: FakeRedis, end: SettlementEnd
):
    claimed = await _claimed(_record())
    # The platform's settle runs while the answer holds the record: nothing is held, the end is left.
    assert await settle_question("int-1", end, claimed.timeout_at) is None
    assert _settled_frames(fake_redis) == []

    assert await restore_question("int-1", claimed, web_settings()) == end

    (frame,) = _settled_frames(fake_redis)
    assert {key: frame[key] for key in ("interaction_id", "end")} == {"interaction_id": "int-1", "end": end}
    assert _QUESTION_KEY not in fake_redis.store


async def test_a_settle_retried_after_the_restore_settled_the_card_appends_nothing(fake_redis: FakeRedis):
    claimed = await _claimed(_record())
    await settle_question("int-1", "answered", claimed.timeout_at)
    assert await restore_question("int-1", claimed, web_settings()) == "answered"

    assert await settle_question("int-1", "answered", claimed.timeout_at) is None

    assert len(_settled_frames(fake_redis)) == 1


async def test_a_restore_past_the_deadline_writes_nothing(fake_redis: FakeRedis):
    stale = _record(-1)

    assert await restore_question("int-1", stale, web_settings()) == "lapsed"

    assert fake_redis.store == {}


async def test_a_restore_whose_batch_was_sent_again_finds_its_own_record_and_is_restored(fake_redis: FakeRedis):
    claimed = await _claimed(_record())
    # The first send of the batch wrote the record; the re-send's SET NX meets that same record.
    assert await restore_question("int-1", claimed, web_settings()) == "restored"
    written = fake_redis.store[_QUESTION_KEY]

    assert await restore_question("int-1", claimed, web_settings()) == "restored"

    assert fake_redis.store[_QUESTION_KEY] == written
    assert await claim_question("int-1") == replace(claimed, restores=1)


async def test_a_resent_restore_still_settles_the_card_with_the_end_it_finds(fake_redis: FakeRedis):
    claimed = await _claimed(_record())
    assert await settle_question("int-1", "withdrawn", claimed.timeout_at) is None
    # The first send of the restore's batch wrote the record and its reply was lost.
    await reserve_question("int-1", replace(claimed, restores=1))

    assert await restore_question("int-1", claimed, web_settings()) == "withdrawn"

    (frame,) = _settled_frames(fake_redis)
    assert frame["end"] == "withdrawn"
    assert _QUESTION_KEY not in fake_redis.store


async def test_a_refused_restore_whose_record_is_claimed_again_before_its_read_does_not_raise(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    claimed = await _claimed(_record())
    await reserve_question("int-1", replace(claimed, restores=1))

    async def _claimed_since(interaction_id: str) -> None:
        return None

    monkeypatch.setattr(settlement_module, "read_question_raw", _claimed_since)

    assert await restore_question("int-1", claimed, web_settings()) == "restored"


async def test_a_restore_over_a_record_already_held_raises_and_leaves_it(fake_redis: FakeRedis):
    claimed = await _claimed(_record())
    held = replace(_record(), callback_url="https://app.example/next")
    await reserve_question("int-1", held)

    with pytest.raises(RuntimeError, match="already held"):
        await restore_question("int-1", claimed, web_settings())

    assert await claim_question("int-1") == held


async def test_a_restore_that_reads_an_end_mark_holding_no_settlement_end_raises_and_leaves_the_record(
    fake_redis: FakeRedis,
):
    claimed = await _claimed(_record())
    fake_redis.store[question_end_key("int-1")] = "expired"

    with pytest.raises(ValueError, match="'expired'"):
        await restore_question("int-1", claimed, web_settings())

    assert await claim_question("int-1") == replace(claimed, restores=1)
    assert _settled_frames(fake_redis) == []


async def test_a_settle_keeps_the_transcript_to_the_chat_s_own_life_and_size(fake_redis: FakeRedis):
    await _set_own(transcript_ttl_seconds=3600, transcript_max_entries=1)
    await append_message(IDENTITY, VISITOR_ID, "in", "hello")
    record = _record()
    await reserve_question("int-1", record)

    assert await settle_question("int-1", "answered", record.timeout_at) == record

    assert fake_redis.ttls[TRANSCRIPT_KEY] == 3600
    assert [fields["event"] for _, fields in fake_redis.streams[TRANSCRIPT_KEY]] == ["chat.settled"]


async def test_a_restore_that_settles_the_card_takes_the_settings_it_is_handed(fake_redis: FakeRedis):
    claimed = await _claimed(_record())
    await settle_question("int-1", "answered", claimed.timeout_at)
    own = web_settings().model_copy(update={"transcript_ttl_seconds": 3600})

    assert await restore_question("int-1", claimed, own) == "answered"

    assert fake_redis.ttls[TRANSCRIPT_KEY] == 3600
