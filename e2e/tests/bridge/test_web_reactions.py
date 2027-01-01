"""An emoji on a message of the web chat, put by the visitor and put on the visitor's message.

The visitor's tap, and its removal, reach the route's tool target as an event of the kind ``reaction`` carrying the
text of the message tapped, and stay on the transcript the page replays. An emoji put by the conversation's reaction
route arrives on the visitor's stream naming the visitor's own message.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from tai42_e2e.webchat import WebChatClient

from ._bridge_support import (
    BridgeHarness,
    create_web_tool_route,
    open_visitor,
    outbound_message,
    wait_probe_entries,
    wait_record_status,
)

pytestmark = pytest.mark.needs(
    "kind:channels:web",
    "kind:identity",
    "probe-tools",
    "setting:conversations",
    "setting:seeded-access-control",
    "store:redis",
)

_EMOJI = "👍"
_REACTION_FRAME = "chat.message_reaction"
_REPLY_PREFIX = "re:"


@dataclass(frozen=True)
class _Chat:
    """A visitor's chat holding one message and its answer: the route, the probe key its turns record their ``event``
    under, the message's record id, and the answer's frame."""

    web: WebChatClient
    route_name: str
    probe: str
    message_id: str
    answer: dict[str, Any]


async def _answered_chat(bridge: BridgeHarness, uniq: Callable[[str], str], tag: str) -> _Chat:
    """Open a chat whose target records each turn's ``event`` and answers a message ``re:<message>``."""
    probe = uniq(f"{tag}-probe")
    route_name, identity = await create_web_tool_route(
        bridge,
        uniq,
        tag,
        tool="e2e_record_and_reply",
        start_expr=(
            f"{{key: {json.dumps(probe)}, value: (.event | tojson), "
            f'reply: ({json.dumps(_REPLY_PREFIX)} + (.message // "event"))}}'
        ),
    )
    web = await open_visitor(bridge, identity)
    text = uniq(f"{tag}-in")
    sent = await web.send(text)
    assert sent.status_code == 200, sent.text
    message_id = sent.json()["data"]["message_id"]
    frames = await web.frames(until=outbound_message(f"{_REPLY_PREFIX}{text}"), deadline=40.0)
    # The answer's frame precedes the record of its send, which is what a reaction's message is read from.
    await wait_record_status(bridge, route_name, message_id, {"provisional", "delivered"})
    return _Chat(web, route_name, probe, message_id, frames[-1][1])


async def _tap(chat: _Chat, *, removed: bool = False) -> None:
    """Put the visitor's emoji on the answer, or take it off."""
    response = await chat.web.react(chat.answer["id"], _EMOJI, removed=removed)
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"reacted": True, "visitor_id": chat.web.visitor_id}


async def _recorded_events(bridge: BridgeHarness, chat: _Chat, count: int) -> list[dict[str, Any]]:
    """The events of the chat's first ``count`` turns after its message's, in turn order."""
    message, *events = [
        json.loads(entry["value"]) for entry in await wait_probe_entries(bridge, chat.probe, count + 1, deadline=40.0)
    ]
    assert message is None
    return events


def _reaction_payload(chat: _Chat, *, removed: bool) -> dict[str, Any]:
    """The payload of the event the visitor's tap on the answer makes."""
    return {
        "emoji": _EMOJI,
        "removed": removed,
        "participant": chat.web.visitor_id,
        "message": {"message_id": chat.answer["id"], "status": "found", "text": chat.answer["text"]},
    }


def _reactions(frames: list[tuple[str, dict]]) -> list[dict[str, Any]]:
    """The reaction frames among ``frames``, in order, each without the ``id`` and ``ts`` the server minted."""
    reactions = [data for event, data in frames if event == _REACTION_FRAME]
    assert all(data["id"] and data["ts"] for data in reactions), reactions
    return [{key: value for key, value in data.items() if key not in {"id", "ts"}} for data in reactions]


def _reaction(message_id: str, direction: str, *, removed: bool = False) -> dict[str, Any]:
    return {"message_id": message_id, "direction": direction, "emoji": _EMOJI, "removed": removed}


async def test_a_tap_reaches_the_target_with_the_message_s_text_and_shows_after_a_reload(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    chat = await _answered_chat(bridge, uniq, "react-in")

    await _tap(chat)

    (event,) = await _recorded_events(bridge, chat, 1)
    assert event["kind"] == "reaction"
    assert event["payload"] == _reaction_payload(chat, removed=False)
    assert _reactions(await chat.web.frames()) == [_reaction(chat.answer["id"], "in")]


async def test_a_removal_reaches_the_target_as_an_event_of_its_own_and_follows_the_tap_on_the_transcript(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    chat = await _answered_chat(bridge, uniq, "react-off")

    await _tap(chat)
    await _tap(chat, removed=True)

    put, taken_off = await _recorded_events(bridge, chat, 2)
    assert put["payload"] == _reaction_payload(chat, removed=False)
    assert taken_off["kind"] == "reaction"
    assert taken_off["payload"] == _reaction_payload(chat, removed=True)
    assert taken_off["id"] != put["id"]
    assert _reactions(await chat.web.frames()) == [
        _reaction(chat.answer["id"], "in"),
        _reaction(chat.answer["id"], "in", removed=True),
    ]


async def test_a_reaction_out_by_the_route_names_the_visitor_s_message_on_the_visitor_s_stream(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    chat = await _answered_chat(bridge, uniq, "react-out")

    answer = await bridge.api().post(
        f"/api/conversations/{chat.route_name}/messages/{chat.message_id}/reaction", json={"emoji": _EMOJI}
    )

    assert answer == {"reacted": True}
    frames = await chat.web.frames(until=lambda event, _data: event == _REACTION_FRAME)
    (visitor_message,) = [data for event, data in frames if event == "chat.message" and data["direction"] == "in"]
    assert visitor_message["id"] == chat.message_id
    assert _reactions(frames) == [_reaction(visitor_message["medium_message_id"], "out")]
