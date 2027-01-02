"""The read door of the replies a route may word."""

from __future__ import annotations

import pytest
from tai42_contract.conversations import ReplyTextDeclaration
from tests._fakes.addressing_channels import NotifyRecordingChannel

from tai42_skeleton.conversations.reply_codes import PLATFORM_REPLY_TEXTS
from tai42_skeleton.operations.conversations import list_conversation_reply_codes
from tai42_skeleton.operations.errors import BadRequestError

_VISIT_OVER = ReplyTextDeclaration(code="visit_over", description="The visit ended.", default="Your visit is over.")


class _OwnReplies(NotifyRecordingChannel):
    reply_texts = (_VISIT_OVER,)


@pytest.mark.parametrize("door", [None, "api:conversations-messages", "channel:plain"])
async def test_a_door_with_no_replies_of_its_own_admits_the_platform_s(register_channel, door):
    register_channel("plain", NotifyRecordingChannel())
    codes = await list_conversation_reply_codes(door)
    assert (codes.platform, codes.channel) == (list(PLATFORM_REPLY_TEXTS.values()), [])


async def test_a_channel_s_door_admits_its_own_too(register_channel):
    register_channel("fakechan", _OwnReplies())
    codes = await list_conversation_reply_codes("channel:fakechan")
    assert (codes.platform, codes.channel) == (list(PLATFORM_REPLY_TEXTS.values()), [_VISIT_OVER])
    counted = next(item for item in codes.model_dump(mode="json")["platform"] if item["code"] == "field_min_items")
    assert counted == {
        "code": "field_min_items",
        "description": "Fewer options are chosen than the field takes.",
        "default": {"one": "Choose at least {min} option", "other": "Choose at least {min} options"},
        "tokens": ["min"],
        "required_tokens": [],
        "plural_token": "min",
    }


@pytest.mark.parametrize("door", ["channel:", "webhook", "channel:missing"])
async def test_a_door_no_route_can_have_is_refused(register_channel, door):
    with pytest.raises(BadRequestError):
        await list_conversation_reply_codes(door)
