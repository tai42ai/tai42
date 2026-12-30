"""Questions open in one Telegram chat: each takes the reply or the tap on its own message alone.

A message that quotes neither is the chat's own, as is one that quotes the same message number in another chat. A
reply the question does not take, sent on to a chat no route answers, is told to the deployment as an event.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_doors import telegram_inbound_path, telegram_status
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import FakeTelegram
from tai42_e2e.connections import account_connection
from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.manifests import TELEGRAM_BOT_ID, TELEGRAM_DEFAULT_RECIPIENT
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.stack import TaiStack

pytestmark = [
    pytest.mark.leg("mock", "telegram"),
    pytest.mark.needs(
        "kind:channels:telegram",
        "kind:identity",
        "helper:channel-fake:telegram",
        "probe-tools",
        "setting:CHANNEL_TELEGRAM_WEBHOOK_SECRET",
        "setting:conversations:redis",
        "setting:hooks",
        "setting:seeded-access-control",
        "setting:tool:ask",
        "store:redis",
    ),
    pytest.mark.usefixtures("media_bridge_default_accounts"),
]


async def test_each_question_open_in_a_chat_takes_its_own_answer(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, root = media_bridge_stack
    api = stack.api(port=stack.port_b)
    secret = stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"]
    chat, stranger = TELEGRAM_DEFAULT_RECIPIENT, fresh_digits(10)
    typed, tapped = uniq("typed-question"), uniq("tapped-question")
    stay, words = uniq("stay"), uniq("words")
    runs_as, _token = await mint_admin_key(api, uniq)

    async def ended(posted: SignedInbound) -> str:
        return await telegram_status(stack, telegram_inbound_path(TELEGRAM_BOT_ID), posted)

    def quoting(question: dict[str, Any], text: str, *, chat_id: str = chat) -> SignedInbound:
        return fake_telegram.build_inbound(
            secret=secret, chat_id=chat_id, reply_to_message_id=question["message_id"], text=text
        )

    async def both_open() -> bool:
        return all([await is_pending(stack, stack.port_b, root, question) for question in (typed, tapped)])

    unrouted = uniq("unrouted")
    await api.post(
        "/api/hooks",
        json={
            "name": uniq("unrouted-hook").replace("_", "-"),
            "topic": "conversations_inbound_unrouted",
            "target_kind": "tool",
            "target_name": "e2e_record",
            "start_expr": {
                "content": f'{{key: "{unrouted}", value: ([.channel, .client_address, .reason] | join(" "))}}'
            },
            "runs_as": runs_as,
        },
    )
    choice = {"answer_format": "select", "options": [stay, uniq("leave")], "on_mismatch": "bridge"}
    asks = [
        asyncio.create_task(
            ask_over(stack.mcp(port=stack.port_a, auth=root), {"question": question, "channel": "telegram", **shape})
        )
        for question, shape in ((typed, {}), (tapped, choice))
    ]
    try:
        by_reply, by_tap = [await wait_one_send(fake_telegram, question) for question in (typed, tapped)]
        assert [by_reply["chat_id"], by_tap["chat_id"]] == [chat, chat]

        assert await ended(quoting(by_tap, uniq("neither-option"))) == "accepted"
        (told,) = await wait_decoded_records(stack, unrouted)
        assert told["value"] == f"telegram {chat} no_route"

        async with recording_route(
            api,
            uniq("questions-route").replace("_", "-"),
            channel="telegram",
            connection_id=await account_connection(api, "telegram", TELEGRAM_BOT_ID),
            target_kind="tool",
            target_name=ECHO_TOOL,
            runs_as=runs_as,
            start_expr={"content": ECHO_START},
        ):
            own, elsewhere = uniq("the-chats-own"), uniq("another-chats")
            plain = fake_telegram.build_inbound_text(secret=secret, chat_id=chat, text=own)
            assert await ended(plain) == "accepted"
            assert await ended(quoting(by_reply, elsewhere, chat_id=stranger)) == "accepted"
            assert (await wait_one_send(fake_telegram, own))["chat_id"] == chat
            assert (await wait_one_send(fake_telegram, elsewhere))["chat_id"] == stranger
            assert await both_open()

            keyboard = by_tap["reply_markup"]["inline_keyboard"]
            (button,) = [button for row in keyboard for button in row if button["text"] == stay]
            tap = fake_telegram.build_callback_query(
                secret=secret,
                chat_id=chat,
                message_id=by_tap["message_id"],
                data=button["callback_data"],
                keyboard=keyboard,
            )
            assert await ended(tap) == "forwarded"
            assert await asyncio.wait_for(asks[1], timeout=15.0) == stay
            assert not asks[0].done()
            assert await ended(quoting(by_reply, words)) == "forwarded"
            assert await asyncio.wait_for(asks[0], timeout=15.0) == words
    finally:
        for ask in asks:
            await cancel_and_wait(ask)
