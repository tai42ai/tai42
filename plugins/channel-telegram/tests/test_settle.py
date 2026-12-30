"""A question that ended at another door: what the channel kept for it is released."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.channels import (
    ChannelDelivery,
    ChannelNotification,
    ChannelSettlement,
    Correlation,
    Option,
    ReplyOption,
)

from tai42_channel_telegram.channel import TelegramChannel

_ANCHOR = "123456:777:42"
_CORRELATION_KEY = f"channel:telegram:corr:{_ANCHOR}"
_OPTIONS_KEY = f"channel:telegram:opts:{_ANCHOR}"
_ASK_KEY = "channel:telegram:ask:int-1"


def _deadline() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=600)


async def _ask(options: list[str] | None = None) -> None:
    await TelegramChannel().deliver(
        ChannelDelivery(
            interaction_id="int-1",
            question="Which one?",
            answer_format="select" if options else "text",
            options=options,
            callback_url="https://example.test/api/interactions/callback/tkt",
            timeout_at=_deadline(),
            sensitive=False,
        )
    )


async def _settle(interaction_id: str = "int-1") -> None:
    await TelegramChannel().settle(
        ChannelSettlement(interaction_id=interaction_id, timeout_at=_deadline(), end="answered")
    )


@pytest.mark.parametrize("options", [["red", "blue"], None])
async def test_a_question_settled_elsewhere_leaves_nothing_behind(http_recorder, fake_redis, options):
    await _ask(options)
    assert _CORRELATION_KEY in fake_redis.store
    assert 599 <= fake_redis.ttls[_ASK_KEY] <= 601

    await _settle()

    assert fake_redis.store == {}
    # The message sent is not touched.
    assert len(http_recorder.requests) == 1


async def test_settling_again_or_a_question_never_sent_does_nothing(http_recorder, fake_redis):
    await _ask(["red", "blue"])
    await _settle("int-other")
    assert set(fake_redis.store) == {_CORRELATION_KEY, _OPTIONS_KEY, _ASK_KEY}
    await _settle()
    await _settle()
    assert fake_redis.store == {}


async def test_settling_leaves_another_questions_record_at_the_anchor(http_recorder, fake_redis):
    await _ask()
    other = Correlation(callback_url="https://example.test/other", interaction_id="int-2", ttl_deadline=_deadline())
    fake_redis.store[_CORRELATION_KEY] = other.model_dump_json()

    await _settle()

    assert set(fake_redis.store) == {_CORRELATION_KEY}


async def test_settling_reads_no_connection(http_recorder, fake_redis, connectors):
    await _ask()
    connectors.connections.clear()
    connectors.reads.clear()

    await _settle()

    assert fake_redis.store == {}
    assert connectors.reads == []


async def test_a_notifications_options_are_no_questions(http_recorder, fake_redis):
    options: list[Option] = [ReplyOption(text="a")]
    await TelegramChannel().notify(ChannelNotification(message="Pick one:", options=options))
    await _settle()
    assert set(fake_redis.store) == {_OPTIONS_KEY}
