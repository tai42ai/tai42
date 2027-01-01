"""An emoji a member of a telegram group puts on a message reaches the route as a ``reaction`` event, and one the
route's caller puts on the member's message reaches Telegram.

One update holds the member's whole lists before and after, so each emoji that changed is an event of its own, named
by the update, the emoji and the direction. The same update delivered again makes no further turn.

Driven over the live media-bridge stack; the channel mocks over its in-process stub, so any real
selection breaks the stub and the module is left out of the run.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from tai42_e2e.channel_doors import post_inbound, telegram_status
from tai42_e2e.fresh_digits import fresh_digits

from ._bridge_support import (
    TELEGRAM_INBOUND_PATH,
    BridgeHarness,
    route_thread_id,
    transcript_path,
    wait_channel_send_count,
    wait_probe_entries,
    wait_record_status,
)

pytestmark = [
    pytest.mark.needs(
        "kind:channels:telegram",
        "kind:identity",
        "helper:telegram",
        "probe-tools",
        "setting:conversations",
        "setting:seeded-access-control",
        "store:redis",
    ),
    pytest.mark.leg("mock", "telegram", "slack", "twilio", "whatsapp"),
]

_CUSTOM_EMOJI_ID = "5368324170671202286"


def _emoji(character: str) -> dict[str, str]:
    return {"type": "emoji", "emoji": character}


@dataclass(frozen=True)
class _Answered:
    """A group's message a route answered: the route, the chat and what each side's message is named by."""

    bridge: BridgeHarness
    route: str
    probe: str
    chat_id: str
    text: str
    #: The message's own id at Telegram, and its record's.
    medium_message_id: int
    message_id: str
    #: The route's answer to every turn, and the send that carried the first.
    reply: str
    sent: dict[str, Any]

    async def turns(self, count: int) -> list[dict[str, Any]]:
        """The ``turn`` id and the ``event`` each of the route's ``count`` turns was run with, oldest first."""
        return [json.loads(entry["value"]) for entry in await wait_probe_entries(self.bridge, self.probe, count)]


@asynccontextmanager
async def _answered_message(bridge: BridgeHarness, uniq: Callable[[str], str]) -> AsyncIterator[_Answered]:
    """A message of a new group, answered by a route that records each turn's event."""
    chat_id = f"-100{fresh_digits(10)}"
    route, probe = uniq("tg-reaction-route").replace("_", "-"), uniq("tg-reaction-probe")
    text, reply, runs_as = uniq("tg-reaction-text"), uniq("tg-reaction-reply"), uniq("tg-reaction-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route,
        tool="e2e_record",
        runs_as=runs_as,
        channel="telegram",
        our_identity=bridge.telegram_our_identity,
        start_expr=f'{{key: "{probe}", value: ({{turn: .turn.id, event: .event}} | tojson)}}',
        reply_expr=f'"{reply}"',
    )
    try:
        inbound = bridge.telegram_inbound_text(chat_id=chat_id, text=text)
        assert await telegram_status(bridge.stack, TELEGRAM_INBOUND_PATH, inbound) == "accepted"
        (sent,) = await wait_channel_send_count(bridge.telegram, reply, 1)
        (entry,) = await wait_probe_entries(bridge, probe, 1)
        message_id = json.loads(entry["value"])["turn"]
        # The record names the answer's message at Telegram once its send is settled, not when Telegram takes it.
        await wait_record_status(bridge, route, message_id, {"provisional", "delivered"})
        yield _Answered(
            bridge=bridge,
            route=route,
            probe=probe,
            chat_id=chat_id,
            text=text,
            medium_message_id=json.loads(inbound.body)["message"]["message_id"],
            message_id=message_id,
            reply=reply,
            sent=sent,
        )
    finally:
        await bridge.api().delete(f"/api/conversations/{route}", expect=200)


async def test_an_emoji_on_the_routes_answer_is_an_event_turn_and_one_goes_out_on_the_members_message(
    media_bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    member, update_id = fresh_digits(10), int(fresh_digits(9))
    async with _answered_message(media_bridge, uniq) as answered:
        put = media_bridge.telegram.build_message_reaction(
            secret=media_bridge.telegram_secret,
            chat_id=answered.chat_id,
            message_id=answered.sent["message_id"],
            old=[],
            new=[_emoji("👍")],
            sender_id=member,
            update_id=update_id,
        )
        assert await telegram_status(media_bridge.stack, TELEGRAM_INBOUND_PATH, put) == "accepted"

        _message, reaction = await answered.turns(2)
        assert reaction["event"] == {
            "id": f"{update_id}:👍:added",
            "kind": "reaction",
            "payload": {
                "emoji": "👍",
                "removed": False,
                "participant": member,
                "message": {
                    "message_id": str(answered.sent["message_id"]),
                    "status": "found",
                    "text": answered.reply,
                },
            },
        }
        sends = await wait_channel_send_count(media_bridge.telegram, answered.reply, 2)
        assert [send["chat_id"] for send in sends] == [answered.chat_id] * 2

        path = f"/api/conversations/{answered.route}/messages/{answered.message_id}/reaction"
        assert await media_bridge.api().post(path, json={"emoji": "🔥"}) == {"reacted": True}

        (call,) = media_bridge.telegram.calls.named("setMessageReaction", answered.sent["token"])
        assert {**call.payload, "chat_id": str(call.payload["chat_id"])} == {
            "chat_id": answered.chat_id,
            "message_id": answered.medium_message_id,
            "reaction": [_emoji("🔥")],
        }


async def test_the_same_update_twice_makes_one_turn_per_emoji_that_changed(
    media_bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    stack, member, update_id = media_bridge.stack, fresh_digits(10), int(fresh_digits(9))
    async with _answered_message(media_bridge, uniq) as answered:
        changed = media_bridge.telegram.build_message_reaction(
            secret=media_bridge.telegram_secret,
            chat_id=answered.chat_id,
            message_id=answered.medium_message_id,
            old=[_emoji("🔥"), _emoji("🎉")],
            new=[_emoji("🎉"), _emoji("👍"), {"type": "custom_emoji", "custom_emoji_id": _CUSTOM_EMOJI_ID}],
            sender_id=member,
            update_id=update_id,
        )
        assert await telegram_status(stack, TELEGRAM_INBOUND_PATH, changed) == "accepted"
        again = await post_inbound(stack, TELEGRAM_INBOUND_PATH, changed, port=stack.port_a)
        assert (again.status_code, again.json()) == (200, {"data": {"status": "ignored"}})

        expected = {
            f"{update_id}:🔥:removed": ("🔥", True),
            f"{update_id}:👍:added": ("👍", False),
            f"{update_id}:{_CUSTOM_EMOJI_ID}:added": (_CUSTOM_EMOJI_ID, False),
        }
        # The door writes an event's record before it answers, so the thread holds every event of both deliveries now.
        thread_id = await route_thread_id(media_bridge, answered.route, answered.chat_id)
        records = (await media_bridge.api().get(transcript_path(answered.route, thread_id)))["items"]
        events = [record["inbound_event"]["event_id"] for record in records if record["inbound_kind"] == "event"]
        assert sorted(events) == sorted(expected)

        _message, *reactions = await answered.turns(1 + len(expected))
        payloads = {turn["event"]["id"]: turn["event"]["payload"] for turn in reactions}
        reacted_to = {"message_id": str(answered.medium_message_id), "status": "found", "text": answered.text}
        assert payloads == {
            event_id: {"emoji": emoji, "removed": removed, "participant": member, "message": reacted_to}
            for event_id, (emoji, removed) in expected.items()
        }
        await wait_channel_send_count(media_bridge.telegram, answered.reply, 1 + len(expected))
