"""An emoji on a Slack message, in and out.

One a person puts on a message, or takes off, is a turn of its own that names the message; Slack's second delivery of
the event makes none. One the platform puts goes on the person's message with the workspace's own bot token.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Literal

import pytest

from tai42_e2e.channel_doors import SLACK_INBOUND_PATH, post_inbound
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import SLACK_PARTICIPANT_USER, SLACK_TEAM, FakeSlack
from tai42_e2e.connections import connected_account
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.manifests import channel_account_fields
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.stack import TaiStack

from ._slack_support import SLACK_NEEDS, signing_secret

pytestmark = [
    pytest.mark.leg("mock", "slack"),
    pytest.mark.needs(
        *SLACK_NEEDS,
        "kind:identity",
        "probe-tools",
        "store:redis",
        "setting:conversations:redis",
        "setting:seeded-access-control",
    ),
]

# What one turn carries: its record's id, a message's words, and an event's own block.
_TURN = '{{key: "{probe}", value: ({{id: .turn.id, words: .message, event: .event}} | tostring)}}'


@dataclass(frozen=True)
class _Conversation:
    """A conversation of the connected workspace, on a route whose turns are recorded, with one message in it."""

    stack: TaiStack
    api: ApiClient
    slack: FakeSlack
    route: str
    probe: str
    channel: str
    words: str
    message_ts: str

    async def turns(self, count: int) -> list[dict[str, Any]]:
        """The turns so far, once there are at least ``count``."""
        return [
            json.loads(record["value"]) for record in await wait_decoded_records(self.stack, self.probe, count=count)
        ]

    async def react(self, kind: Literal["reaction_added", "reaction_removed"], reaction: str, event_id: str) -> str:
        """Deliver the person's ``reaction`` on the message as Slack does; what the door made of it."""
        return await _delivered(
            self.stack,
            self.slack.build_reaction(
                kind,
                signing_secret=signing_secret(self.stack),
                channel=self.channel,
                message_ts=self.message_ts,
                reaction=reaction,
                event_id=event_id,
            ),
        )


async def _delivered(stack: TaiStack, inbound: SignedInbound) -> str:
    """The status the Slack door answers ``inbound``, which it took with a 200."""
    answer = await post_inbound(stack, SLACK_INBOUND_PATH, inbound)
    assert answer.status_code == 200, answer.text
    return answer.json()["status"]


def _event() -> str:
    return f"Ev{uuid.uuid4().hex}"


@pytest.fixture
async def conversation(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> AsyncIterator[_Conversation]:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    runs_as, _token = await mint_admin_key(api, uniq)
    probe, words = uniq("slack-reactions"), uniq("slack-reactions-words")
    channel = f"C0{uuid.uuid4().hex[:10].upper()}"
    async with recording_route(
        api,
        uniq("slack-reactions-route").replace("_", "-"),
        channel="slack",
        connection_id=await connected_account(api, "slack", SLACK_TEAM),
        target_kind="tool",
        target_name="e2e_record",
        runs_as=runs_as,
        start_expr={"content": _TURN.format(probe=probe)},
    ) as route:
        message = fake_slack.build_inbound(
            signing_secret=signing_secret(stack),
            channel=channel,
            thread_ts="1700000000.000100",
            text=words,
            event_id=_event(),
        )
        assert await _delivered(stack, message) == "accepted"
        message_ts = json.loads(message.body)["event"]["ts"]
        yield _Conversation(stack, api, fake_slack, route, probe, channel, words, message_ts)


async def test_an_emoji_put_and_taken_off_is_a_turn_each_and_a_second_delivery_none(
    conversation: _Conversation,
) -> None:
    put, taken_off = _event(), _event()

    assert await conversation.react("reaction_added", "thumbsup", put) == "accepted"
    assert await conversation.react("reaction_added", "thumbsup", put) == "duplicate"
    assert await conversation.react("reaction_removed", "thumbsup", taken_off) == "accepted"

    # The turns of a conversation run in order, so one of the second delivery would stand before the last.
    message, *reactions = await conversation.turns(3)
    assert (message["words"], message["event"]) == (conversation.words, None)
    assert [turn["event"] for turn in reactions] == [
        {
            "id": event_id,
            "kind": "reaction",
            "payload": {
                "emoji": "thumbsup",
                "removed": removed,
                "participant": SLACK_PARTICIPANT_USER,
                "message": {
                    "message_id": conversation.message_ts,
                    "status": "found",
                    "text": conversation.words,
                },
            },
        }
        for event_id, removed in ((put, False), (taken_off, True))
    ]


async def test_an_emoji_goes_out_on_the_persons_message(conversation: _Conversation) -> None:
    (message,) = await conversation.turns(1)

    answer = await conversation.api.post(
        f"/api/conversations/{conversation.route}/messages/{message['id']}/reaction", json={"emoji": "eyes"}
    )

    assert answer == {"reacted": True}
    put = [reaction for reaction in conversation.slack.reactions if reaction["channel"] == conversation.channel]
    assert put == [
        {
            "token": channel_account_fields("slack")["bot_token"],
            "channel": conversation.channel,
            "name": "eyes",
            "timestamp": conversation.message_ts,
        }
    ]
