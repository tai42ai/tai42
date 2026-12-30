"""A run starts and stops its conversation's working-on-it indicator by hand, with ``signal_working``, end to end.

The run is a turn whose target runs its steps one after another, holding after each
(``e2e_run_steps``), so every indicator frame is told apart from the one before it:

* web: the run sends its visitor a message mid-way and starts the indicator: an active ``chat.working``
  frame follows the message; it stops it: an inactive frame, and no more while the turn still works;
* the ``stub_working`` counting channel under a low ceiling: a longer time is cut to the ceiling;
* telegram, whose indicator has no stop: a start is one ``sendChatAction``, a stop is none and ends the
  refreshes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.channel_doors import telegram_inbound_path, telegram_status
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import FakeTelegram
from tai42_e2e.connections import start_connect
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.manifests.bridge import WORKING_SIGNAL_CAPPED_MAX_SECONDS
from tai42_e2e.probe_records import decoded_records, wait_decoded_records
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e.webchat import WebChatClient

pytestmark = pytest.mark.needs(
    "kind:identity",
    "probe-tools",
    "store:redis",
    "setting:conversations:redis",
    "setting:seeded-access-control",
)

_TOOL = "e2e_run_steps"

# How long a step is held before the next: long enough for its frame to land, and together shorter
# than the refresh interval of every channel driven here, so no refresh falls between two steps.
_BETWEEN_SECONDS = 1.0

# How long the turn works on after the stop: past the refresh interval of every channel driven here.
_AFTER_STOP_SECONDS = 7.0


def _step(tool: str, arguments: dict[str, Any], hold_seconds: float = _BETWEEN_SECONDS) -> dict[str, Any]:
    return {"tool": tool, "arguments": arguments, "hold_seconds": hold_seconds}


#: The turn's own first frame is out before the step after this one.
_SETTLE = _step("e2e_echo", {"payload": "settle"})
_START = _step("signal_working", {"action": "start", "seconds": 30})
_STOP = _step("signal_working", {"action": "stop"}, _AFTER_STOP_SECONDS)


def _start_expr(key: str, steps: list[dict[str, Any]], reply: str) -> dict[str, str]:
    return {"content": json.dumps({"key": key, "steps": steps, "reply": reply})}


def _signal_answers(stack: TaiStack, key: str) -> list[dict[str, Any]]:
    """What each ``signal_working`` step answered the run, in order."""
    return [record["result"] for record in decoded_records(stack, key) if record["tool"] == "signal_working"]


@pytest.mark.needs("kind:channels:web", "setting:tool:notify_user")
async def test_web_shows_a_frame_at_the_start_and_clears_it_for_good_at_the_stop(
    working_signal_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root_token = working_signal_stack
    api = stack.api(stack.port_b)
    identity = uniq("wst-site").replace("_", "-")
    key, notice, reply = uniq("wst-web"), uniq("wst-notice"), uniq("wst-reply")
    steps = [_SETTLE, _step("notify_user", {"message": notice, "channel": "web"}), _START, _STOP]
    runs_as, _key = await mint_admin_key(api, uniq)
    async with recording_route(
        api,
        uniq("wst-route").replace("_", "-"),
        channel="web",
        our_identity=identity,
        target_kind="tool",
        target_name=_TOOL,
        runs_as=runs_as,
        # The visitor's address is the message's own, so the notice's recipient is composed as the turn starts.
        start_expr={
            "content": f".sender as $sender | {_start_expr(key, steps, reply)['content']} "
            f'| .steps[1].arguments.recipient = "{identity}:" + $sender'
        },
    ):
        web, page = await WebChatClient.open_page(
            stack.origin(stack.port_b), identity, store_url=stack.resources.redis_url
        )
        assert page.status_code == 200, page.text
        reading = asyncio.create_task(
            web.frames(until=lambda event, data: event == "chat.message" and data["text"] == reply, deadline=60.0)
        )
        try:
            sent = await web.send(uniq("wst-msg"))
            assert sent.status_code == 200, sent.text
            frames = await reading
        finally:
            await cancel_and_wait(reading)

    noticed = next(i for i, (event, data) in enumerate(frames) if event == "chat.message" and data["text"] == notice)
    after_notice = [data["active"] for event, data in frames[noticed:] if event == "chat.working"]
    assert after_notice == [True, False], frames
    assert _signal_answers(stack, key) == [{"signal": "shown", "seconds": 30}, {"signal": "hidden"}]


@pytest.mark.needs("setting:CONVERSATIONS_WORKING_SIGNAL_MAX_SECONDS=1.2", "setting:tai42_e2e_fixtures.stub_channel")
async def test_a_time_over_the_ceiling_is_cut_to_it(
    working_signal_capped_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, root_token = working_signal_capped_stack
    api = stack.api(stack.port_b)
    our_identity, user = uniq("wst-id").replace("_", "-"), uniq("wstuser").replace("_", "-")
    key, reply = uniq("wst-cap"), uniq("wst-reply")
    # The turn's own stretch is over, and cleared, before the start.
    own_stretch = _step("e2e_echo", {"payload": "settle"}, WORKING_SIGNAL_CAPPED_MAX_SECONDS + 1)
    start = _step("signal_working", {"action": "start", "seconds": 500}, WORKING_SIGNAL_CAPPED_MAX_SECONDS + 1)
    runs_as, _key = await mint_admin_key(api, uniq)
    async with recording_route(
        api,
        uniq("wst-route").replace("_", "-"),
        channel="stub_working",
        our_identity=our_identity,
        target_kind="tool",
        target_name=_TOOL,
        runs_as=runs_as,
        start_expr=_start_expr(key, [own_stretch, start, _step("e2e_echo", {"payload": "over"}, 5.0)], reply),
    ):
        async with stack.mcp(port=stack.port_a, auth=root_token) as mcp:
            accepted = await mcp.call_tool(
                "e2e_channel_inbound",
                {
                    "channel": "stub_working",
                    "our_identity": our_identity,
                    "client_address": user,
                    "provider_message_id": uniq("wstpmid").replace("_", "-"),
                    "text": uniq("wst-msg"),
                },
            )
        assert not accepted.is_error, accepted
        # The last step runs while the turn still works: whatever the signal shows by now, the start showed.
        await wait_decoded_records(stack, key, count=3)
        calls = [call["active"] for call in decoded_records(stack, f"working_signal:{user}")]

    assert _signal_answers(stack, key) == [{"signal": "shown", "seconds": WORKING_SIGNAL_CAPPED_MAX_SECONDS}]
    assert calls.count(False) == 2, calls
    assert calls[-1] is False, calls


@pytest.mark.leg("mock", "telegram")
@pytest.mark.needs("kind:connectors", "kind:channels:telegram", "helper:channel-fake:telegram")
async def test_telegram_sends_one_action_at_the_start_and_none_from_the_stop(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    bot_id, chat_id = fresh_digits(10), fresh_digits(9)
    key, reply = uniq("wst-tg"), uniq("wst-reply")
    made = await start_connect(api, "telegram", way="paste", fields={"bot_token": f"{bot_id}:{uniq('secret')}"})
    runs_as, _key = await mint_admin_key(api, uniq)
    async with recording_route(
        api,
        uniq("wst-route").replace("_", "-"),
        channel="telegram",
        connection_id=made["connection_id"],
        target_kind="tool",
        target_name=_TOOL,
        runs_as=runs_as,
        start_expr=_start_expr(key, [_SETTLE, _START, _STOP], reply),
    ):
        update = fake_telegram.build_inbound_text(
            secret=stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"], chat_id=chat_id, text="go"
        )
        assert await telegram_status(stack, telegram_inbound_path(bot_id), update) == "accepted"

        async def replied() -> list[dict[str, Any]]:
            return fake_telegram.sends_matching(reply)

        await wait_for_async(replied, deadline=30.0, message="the turn never answered")

    shown = [call for call in fake_telegram.calls.named("sendChatAction") if str(call.payload["chat_id"]) == chat_id]
    # The turn's own first one, then the start's.
    assert len(shown) == 2, shown
    assert _signal_answers(stack, key) == [{"signal": "shown", "seconds": 30}, {"signal": "hidden"}]
