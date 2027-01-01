"""A WhatsApp reaction, in and out.

A person's emoji on a message reaches the route's tool as a ``reaction`` event that carries the emoji, who put it and
the message it stands on, and the tool's answer goes back to them; an emoji taken off reaches it with no emoji. The
same reaction delivered twice is one turn. The reaction route puts an emoji on the person's own message, from the
number they wrote to.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.recorded_sends import wait_one_send

from ._bridge_support import (
    BridgeHarness,
    post_whatsapp,
    route_thread_id,
    transcript_path,
    wait_probe_entries,
)

pytestmark = [
    pytest.mark.needs(
        "kind:channels:whatsapp",
        "kind:identity",
        "probe-tools",
        "helper:whatsapp",
        "setting:conversations",
        "setting:seeded-access-control",
        "store:redis",
    ),
    pytest.mark.leg("mock", "whatsapp"),
]

_EMOJI = "👍"
_REPLY_PREFIX = "re:"


@dataclass(frozen=True)
class _Chat:
    """A person's conversation with a number of its own, whose route's tool records each turn under ``probe`` and
    answers a message with its text and an event with its id, each after ``_REPLY_PREFIX``."""

    bridge: BridgeHarness
    route: str
    probe: str
    number: str
    person: str

    async def write(self, text: str) -> tuple[str, dict[str, Any]]:
        """Have the person write ``text``; its wamid and the answer sent to it."""
        wamid = f"wamid.{fresh_digits(20)}"
        inbound = self.bridge.whatsapp_inbound(phone_number_id=self.number, wa_id=self.person, text=text, wamid=wamid)
        await post_whatsapp(self.bridge.stack, inbound)
        return wamid, await self.answer_to(text)

    def reaction(self, wamid: str, *, on: str, emoji: str | None) -> SignedInbound:
        """The person's reaction ``wamid``: ``emoji`` on the message ``on``, or theirs taken off it."""
        return self.bridge.fake_whatsapp.build_inbound_reaction(
            app_secret=self.bridge.whatsapp_secret,
            phone_number_id=self.number,
            wa_id=self.person,
            message_id=on,
            emoji=emoji,
            wamid=wamid,
        )

    async def answer_to(self, said: str) -> dict[str, Any]:
        """The one answer sent to the message or the event ``said``."""
        return await wait_one_send(self.bridge.fake_whatsapp, _REPLY_PREFIX + said)

    async def turns(self, count: int) -> list[dict[str, Any]]:
        """The ``{turn, event}`` each of the ``count`` turns was started with, in turn order."""
        return [json.loads(entry["value"]) for entry in await wait_probe_entries(self.bridge, self.probe, count)]


@pytest.fixture
async def chat(bridge: BridgeHarness, uniq: Callable[[str], str]) -> _Chat:
    route, runs_as, probe = uniq("wa-reaction-route").replace("_", "-"), uniq("wa-reaction-exec"), uniq("wa-reaction")
    number = fresh_digits(15)
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route,
        tool="e2e_record_and_reply",
        runs_as=runs_as,
        channel="whatsapp",
        our_identity=number,
        start_expr=(
            f"{{key: {json.dumps(probe)}, value: ({{turn: .turn.id, event: .event}} | tojson), "
            f"reply: ({json.dumps(_REPLY_PREFIX)} + (.message // .event.id))}}"
        ),
    )
    return _Chat(bridge, route, probe, number, fresh_digits(13))


async def test_a_reaction_and_its_removal_each_reach_the_target_with_the_message_they_are_on(
    chat: _Chat, uniq: Callable[[str], str]
) -> None:
    text = uniq("hello")
    _, answer = await chat.write(text)
    put, taken_off = f"wamid.{fresh_digits(20)}", f"wamid.{fresh_digits(20)}"

    for wamid, emoji in ((put, _EMOJI), (taken_off, None)):
        await post_whatsapp(chat.bridge.stack, chat.reaction(wamid, on=answer["wamid"], emoji=emoji))
        assert (await chat.answer_to(wamid))["to"] == chat.person

    message = {"message_id": answer["wamid"], "status": "found", "text": _REPLY_PREFIX + text}
    facts = {"participant": chat.person, "message": message}
    assert [turn["event"] for turn in await chat.turns(3)] == [
        None,
        {"id": put, "kind": "reaction", "payload": {"emoji": _EMOJI, "removed": False, **facts}},
        {"id": taken_off, "kind": "reaction", "payload": {"emoji": None, "removed": True, **facts}},
    ]


async def test_a_reaction_delivered_twice_makes_one_turn(chat: _Chat, uniq: Callable[[str], str]) -> None:
    _, answer = await chat.write(uniq("hello"))
    wamid = f"wamid.{fresh_digits(20)}"
    reaction = chat.reaction(wamid, on=answer["wamid"], emoji=_EMOJI)

    await post_whatsapp(chat.bridge.stack, reaction)
    await post_whatsapp(chat.bridge.stack, reaction)

    # A turn's record is written before its delivery is answered, so the transcript holds every turn the two made.
    thread_id = await route_thread_id(chat.bridge, chat.route, chat.person)
    transcript = await chat.bridge.api().get(transcript_path(chat.route, thread_id, order="asc"))
    assert [item["inbound_kind"] for item in transcript["items"]] == ["message", "event"]
    await chat.answer_to(wamid)
    await chat.turns(2)


async def test_the_reaction_route_puts_the_emoji_on_the_person_s_message(
    chat: _Chat, uniq: Callable[[str], str]
) -> None:
    wamid, _ = await chat.write(uniq("hello"))
    (turn,) = await chat.turns(1)

    answer = await chat.bridge.api().post(
        f"/api/conversations/{chat.route}/messages/{turn['turn']}/reaction", json={"emoji": _EMOJI}
    )

    assert answer == {"reacted": True}
    (sent,) = chat.bridge.fake_whatsapp.payloads_matching(wamid)
    assert (sent["phone_number_id"], sent["to"], sent["type"]) == (chat.number, chat.person, "reaction")
    assert sent["payload"]["reaction"] == {"message_id": wamid, "emoji": _EMOJI}
