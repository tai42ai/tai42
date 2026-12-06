"""Forgetting one conversation thread over a real bridge conversation.

Two turns on one routed twilio pair leave a thread behind. The operator then forgets the
thread through ``DELETE /api/conversations/{route}/thread?thread_id=``, and the transcript
reads back the uniform 404 and the listing empties (the records and indexes are gone).

Forgetting a thread forgets every message the platform sent into it too: a thread holding a
participant's message and its reply, a ``notify_user`` made during that turn, and an ask with the
participant's reply is forgotten through the same door, and afterwards no record, outbound id,
message-ref or ask key in the stack's Redis names any of those messages.

The thread id rides the delete door's ``?thread_id=`` query, the same as the transcript read
door, so it round-trips whatever it holds.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT, BRIDGE_TWILIO_FROM
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.settings import HarnessSettings

from ._bridge_support import (
    ECHO_START,
    ECHO_TOOL,
    BridgeHarness,
    post_twilio_text,
    redis_keys_naming,
    thread_delete_path,
    transcript_path,
    twilio_turn,
)

# The twilio signed inbound is the 'twilio' mock leg.
pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "helper:twilio",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio"),
        reason="the twilio stub is the 'twilio' mock leg; real under TAI_E2E_REAL",
    ),
]


@pytest.mark.needs("probe-tools")
async def test_deleting_a_thread_forgets_its_transcript(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    port = bridge.stack.port_b
    route_name = uniq("l23-route").replace("_", "-")
    runs_as = uniq("l23-exec")
    identity = f"+1555{secrets.randbelow(10**7):07d}"
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=ECHO_TOOL,
        runs_as=runs_as,
        channel="twilio",
        our_identity=identity,
        start_expr=ECHO_START,
    )

    first = uniq("l23-a1")
    second = uniq("l23-a2")
    await twilio_turn(bridge, first, first, our_identity=identity, client=BRIDGE_TWILIO_CLIENT, port=port)
    await twilio_turn(bridge, second, second, our_identity=identity, client=BRIDGE_TWILIO_CLIENT, port=port)

    # The thread is real: it lists, and its transcript reads both exchanges back.
    (listed,) = (await bridge.api().get(f"/api/conversations/{route_name}/threads"))["items"]
    thread_id = listed["thread_id"]
    assert listed["client_address"] == BRIDGE_TWILIO_CLIENT
    transcript = await bridge.api().get(transcript_path(route_name, thread_id))
    assert transcript["total"] == 2

    removed = await bridge.api().delete(thread_delete_path(route_name, thread_id))
    assert removed["thread_id"] == thread_id
    assert removed["removed"] == 2

    # The records and indexes are gone: the transcript is the uniform 404 and the listing empties.
    await bridge.api().get(transcript_path(route_name, thread_id), expect=404)
    assert (await bridge.api().get(f"/api/conversations/{route_name}/threads"))["total"] == 0


@pytest.mark.needs("probe-tools", "setting:router:notifications", "setting:tool:ask", "setting:tool:notify_user")
async def test_deleting_a_thread_forgets_every_key_that_names_its_sends(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    port = bridge.stack.port_b
    route_name = uniq("l23-sends-route").replace("_", "-")
    runs_as = uniq("l23-sends-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    notice = uniq("l23-notice")
    reply = uniq("l23-reply")
    # The route sits on the deployment's own number, the identity an ask goes from, so the ask
    # lands in the same thread as the turn; a tool turn makes the mid-turn ``notify_user``.
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool="notify_user",
        runs_as=runs_as,
        channel="twilio",
        our_identity=BRIDGE_TWILIO_FROM,
        start_expr=f'{{message: "{notice}", channel: "twilio", recipient: .sender}}',
        reply_expr=f'"{reply}"',
    )
    try:
        await post_twilio_text(bridge, "hello", our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, port=port)
        sids = [(await wait_one_send(bridge.fake_twilio, text))["sid"] for text in (notice, reply)]

        question = uniq("l23-question")
        answer = uniq("l23-answer")

        task = asyncio.create_task(
            ask_over(
                bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token),
                {"question": question, "channel": "twilio"},
            )
        )
        try:
            sids.append((await wait_one_send(bridge.fake_twilio, question))["sid"])
            await post_twilio_text(
                bridge, answer, our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, port=port
            )
            assert await asyncio.wait_for(task, timeout=15.0) == answer
        finally:
            await cancel_and_wait(task)

        thread_id = f"bridge:{route_name}:{BRIDGE_TWILIO_CLIENT}"
        items = (await bridge.api().get(transcript_path(route_name, thread_id)))["items"]
        assert sorted((item["origin"], item["sent_by"]) for item in items) == [
            ("client", None),
            ("send", "ask"),
            ("send", "notify"),
        ]
        (asked,) = [item for item in items if item["sent_by"] == "ask"]
        needles = [*(item["message_id"] for item in items), *sids, asked["ask"]["interaction_id"]]
        assert redis_keys_naming(bridge, needles), "the scan found no key naming the thread's messages"

        removed = await bridge.api().delete(thread_delete_path(route_name, thread_id))
        assert removed["removed"] == 3

        await bridge.api().get(transcript_path(route_name, thread_id), expect=404)
        assert redis_keys_naming(bridge, needles) == {}
    finally:
        await bridge.api().delete(f"/api/conversations/{route_name}")
