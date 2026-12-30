"""What one Twilio message carries, and what a failed receipt between two of them stops.

To an SMS number the words, the link and document lines and every picture, video and audio go in one
message, a longer text in pieces with the media on the first. To a ``whatsapp:`` address every
picture, video and audio is a message of its own with no text, in the list's order, then the text. A
question is composed the same way.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT, BRIDGE_TWILIO_FROM
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT

from ._bridge_support import (
    BridgeHarness,
    post_twilio_status,
    post_twilio_text,
    transcript_path,
    wait_record_status,
    wait_send_to,
)

pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "probe-tools",
        "helper:twilio",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.leg("mock", "twilio"),
]

_PICTURE = "https://files.example.com/picture.jpg"
_VIDEO = "https://files.example.com/video.mp4"
_AUDIO = "https://files.example.com/audio.mp3"
_PAGE = "https://example.com/page"
_DOCUMENT = "https://files.example.com/document.pdf"
_MEDIA: list[dict[str, str]] = [
    {"kind": "link", "url": _PAGE, "caption": "Page"},
    {"kind": "image", "url": _PICTURE, "caption": "A picture"},
    {"kind": "document", "url": _DOCUMENT, "filename": "document.pdf"},
    {"kind": "video", "url": _VIDEO},
    {"kind": "audio", "url": _AUDIO},
]
_LINES = f"Page: {_PAGE}\ndocument.pdf: {_DOCUMENT}"
_OPTION_LINES = "1. First\n2. Second\nReply with the text of one option."

# Over the 1600 characters one message takes and under twice that.
_TWO_PIECES_CHARS = 2000


def _two_piece_text(marker: str) -> str:
    return " ".join([marker] * (_TWO_PIECES_CHARS // (len(marker) + 1)))


async def _send_in_a_turn(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    tool: str,
    arguments: dict[str, Any],
    *,
    number: str,
    client: str,
    reply: str | None = None,
) -> str:
    """Have a turn of a message from ``client`` send it the media by ``tool``, called with ``arguments``, and then
    answer ``reply``; the route's name."""
    route_name = uniq("tw-media").replace("_", "-")
    runs_as = uniq("tw-media-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    fixed = json.dumps({**arguments, "channel": "twilio", "media": _MEDIA})
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=tool,
        runs_as=runs_as,
        channel="twilio",
        our_identity=number,
        start_expr=f"{fixed} + {{recipient: .sender}}",
        reply_expr=json.dumps(reply),
    )
    await post_twilio_text(bridge, "hello", our_identity=number, client=client, port=bridge.stack.port_b)
    return route_name


@contextlib.contextmanager
def _first_message_failed(bridge: BridgeHarness, client: str) -> Iterator[None]:
    """Report the first message sent to ``client`` failed, inside its own send, and none of the rest by itself."""
    fake = bridge.fake_twilio
    reported: list[str] = []
    accepted: list[str] = []

    async def fail_the_first() -> None:
        # Held inside the first message's send, so its receipt stands before the next message asks for it.
        send = fake.messages[-1]
        if send["to"] != client or reported:
            return
        reported.append(send["sid"])
        await post_twilio_status(bridge, send, "failed")
        accepted.append(send["sid"])

    fake.receipts.withhold("")
    fake.send_barrier = fail_the_first
    try:
        yield
    finally:
        fake.send_barrier = None
    # A raise inside the send fails the send itself, which stops the rest too.
    assert len(accepted) == 1, "the deployment took no failed receipt of the first message"


def _contents(sends: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    return [(send["body"], send["media_urls"]) for send in sends]


@pytest.mark.needs("setting:tool:notify_user")
async def test_an_sms_carries_the_text_and_every_media_in_one_message(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    text, client = uniq("tw-sms"), f"+1555{fresh_digits(7)}"
    await _send_in_a_turn(
        bridge, uniq, "notify_user", {"message": text}, number=f"+1555{fresh_digits(7)}", client=client
    )
    sends = await wait_send_to(bridge.fake_twilio, to=client)
    assert _contents(sends) == [(f"{text}\n{_LINES}", [_PICTURE, _VIDEO, _AUDIO])]


@pytest.mark.needs("setting:tool:notify_user")
@pytest.mark.parametrize(
    ("prefix", "media"),
    [("", [[_PICTURE, _VIDEO, _AUDIO], []]), ("whatsapp:", [[_PICTURE], [_VIDEO], [_AUDIO], [], []])],
    ids=["sms", "whatsapp"],
)
async def test_a_longer_text_goes_in_pieces_with_its_media_at_the_front(
    prefix: str, media: list[list[str]], bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    text, client = _two_piece_text(uniq("tw-long")), f"{prefix}+1555{fresh_digits(7)}"
    await _send_in_a_turn(
        bridge, uniq, "notify_user", {"message": text}, number=f"{prefix}+1555{fresh_digits(7)}", client=client
    )
    sends = await wait_send_to(bridge.fake_twilio, to=client, count=len(media))
    assert [send["media_urls"] for send in sends] == media
    *alone, first, second = [send["body"] for send in sends]
    assert not any(alone), alone
    assert max(len(first), len(second)) <= 1600
    assert f"{first} {second}".split() == f"{text}\n{_LINES}".split()


@pytest.mark.needs("setting:tool:notify_user")
async def test_a_whatsapp_address_gets_each_media_alone_and_then_the_text(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    text, client = uniq("tw-wa"), f"whatsapp:+1555{fresh_digits(7)}"
    route_name = await _send_in_a_turn(
        bridge, uniq, "notify_user", {"message": text}, number=f"whatsapp:+1555{fresh_digits(7)}", client=client
    )
    sends = await wait_send_to(bridge.fake_twilio, to=client, count=4)
    assert _contents(sends) == [("", [_PICTURE]), ("", [_VIDEO]), ("", [_AUDIO]), (f"{text}\n{_LINES}", [])]

    # One send record names the four messages, in the order they went out.
    (listed,) = (await bridge.api().get(f"/api/conversations/{route_name}/threads"))["items"]
    items = (await bridge.api().get(transcript_path(route_name, listed["thread_id"])))["items"]
    (record,) = [item for item in items if item["sent_by"] == "notify"]
    settled = await wait_record_status(bridge, route_name, record["message_id"], {"delivered"})
    assert [sid for part in settled["sends"] for sid in part["provider_message_ids"]] == [s["sid"] for s in sends]


@pytest.mark.needs("setting:tool:ask", "topology:replicas")
@pytest.mark.usefixtures("bridge_default_accounts")
async def test_a_question_carries_its_media_lines_and_numbered_options(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("tw-question")
    task = asyncio.create_task(
        ask_over(
            bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token),
            {
                "question": question,
                "answer_format": "select",
                "options": ["First", "Second"],
                "channel": "twilio",
                "media": _MEDIA,
            },
        )
    )
    try:
        send = await wait_one_send(bridge.fake_twilio, question)
        await post_twilio_text(
            bridge, "Second", our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, port=bridge.stack.port_b
        )
        assert await asyncio.wait_for(task, timeout=15.0) == "Second"
    finally:
        await cancel_and_wait(task)
    assert _contents([send]) == [(f"{question}\n{_LINES}\n{_OPTION_LINES}", [_PICTURE, _VIDEO, _AUDIO])]


@pytest.mark.needs("setting:tool:ask")
async def test_a_question_to_a_whatsapp_address_comes_after_its_media(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question, reply = uniq("tw-wa-question"), uniq("tw-wa-answered")
    number, client = f"whatsapp:+1555{fresh_digits(7)}", f"whatsapp:+1555{fresh_digits(7)}"
    asked = {"question": question, "answer_format": "select", "options": ["First", "Second"]}
    await _send_in_a_turn(bridge, uniq, "ask", asked, number=number, client=client, reply=reply)
    sends = await wait_send_to(bridge.fake_twilio, to=client, count=4)
    body = f"{question}\n{_LINES}\n{_OPTION_LINES}"
    assert _contents(sends) == [("", [_PICTURE]), ("", [_VIDEO]), ("", [_AUDIO]), (body, [])]

    # The turn holds the question open; its answer ends the turn.
    await post_twilio_text(bridge, "Second", our_identity=number, client=client, port=bridge.stack.port_b)
    await wait_send_to(bridge.fake_twilio, to=client, needle=reply)


async def test_a_failed_receipt_between_two_pieces_stops_the_rest(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    number, client, marker = f"+1555{fresh_digits(7)}", f"+1555{fresh_digits(7)}", uniq("tw-stop")
    route_name = uniq("tw-stop-route").replace("_", "-")
    runs_as = uniq("tw-stop-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=ECHO_TOOL,
        runs_as=runs_as,
        channel="twilio",
        our_identity=number,
        start_expr=ECHO_START,
    )
    with _first_message_failed(bridge, client):
        await post_twilio_text(
            bridge, _two_piece_text(marker), our_identity=number, client=client, port=bridge.stack.port_b
        )
        await wait_send_to(bridge.fake_twilio, to=client, needle=ERROR_ANSWER_TEXT)
    assert len(bridge.fake_twilio.sends_matching(marker)) == 1

    items = (await bridge.api().get(transcript_path(route_name, f"bridge:{route_name}:{client}")))["items"]
    (turn,) = [item for item in items if item["origin"] == "client"]
    assert turn["delivery_status"] == "failed"


@pytest.mark.needs("setting:tool:notify_user")
async def test_a_failed_receipt_after_a_media_of_a_whatsapp_address_stops_the_rest(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    client = f"whatsapp:+1555{fresh_digits(7)}"
    with _first_message_failed(bridge, client):
        await _send_in_a_turn(
            bridge,
            uniq,
            "notify_user",
            {"message": uniq("tw-wa-stop")},
            number=f"whatsapp:+1555{fresh_digits(7)}",
            client=client,
        )
        await wait_send_to(bridge.fake_twilio, to=client, needle=ERROR_ANSWER_TEXT)
    sends = await wait_send_to(bridge.fake_twilio, to=client, count=2)
    assert _contents(sends) == [("", [_PICTURE]), (ERROR_ANSWER_TEXT, [])]
