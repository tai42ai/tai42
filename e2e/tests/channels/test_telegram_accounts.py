"""A Telegram bot's connection: a pasted token, or a bot created in the deployment's manager bot's chat.

A connected bot is named by the numeric id Telegram gives it, and its webhook is pointed at the bot's own door;
a reconnect points it there again and a disconnect removes it. A connected bot is connected once. The door serves the
bot its address names and answers as that bot alone: its replies, its working signal, the files it fetches. A bot's own
limit on a picture's size stands over the installation's.

The sign-up page hands the person a ticket into the manager bot's chat. The chat's start and the created bot move
the ticket on, and the ticket ends the flow: the manager bot hands over the created bot's token, and at a reconnect
its current one. A deployment with no manager bot offers the pasted token alone. A token Telegram refuses is found by
the probe, and the owner is told; a send it refuses says nothing of the token.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import pytest

from tai42_e2e.channel_doors import post_inbound, telegram_inbound_path, telegram_status
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import TINY_PNG, FakeTelegram, MediaBlob, VendorAnswer
from tai42_e2e.connections import (
    assert_connect_fails,
    complete,
    connected_accounts,
    connection_view,
    connector_directory,
    reconnect,
    refused_connect,
    start_connect,
    told_out_of_use,
)
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for_async

from ._account_support import wait_failed_reply
from ._support import opened_page, tool_content_text
from ._vendor_accounts import answering_route, assert_own_image_limit_counts, display_name, flow_of

pytestmark = [
    pytest.mark.leg("mock", "telegram"),
    pytest.mark.needs(
        "kind:connectors",
        "kind:channels:telegram",
        "helper:channel-fake:telegram",
        "topology:replicas",
        "mutable",
        "setting:CHANNEL_TELEGRAM_WEBHOOK_SECRET",
    ),
]

_CONNECTOR = "telegram"
_DOORS = "/api/channels/telegram"
_NOT_FINISHED = "The connect did not finish. Start again from the Connectors screen."
_UNAUTHORIZED = VendorAnswer({"ok": False, "error_code": 401, "description": "Unauthorized"}, 401)
_BAD_GATEWAY = VendorAnswer({"ok": False, "error_code": 502, "description": "Bad Gateway"}, 502)
_BLOCKED = VendorAnswer({"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}, 403)
#: The longest update the bot's door reads.
_UPDATE_BYTES_MAX = 1024 * 1024
_ANSWERING = pytest.mark.needs(
    "kind:identity", "probe-tools", "setting:conversations:redis", "setting:seeded-access-control"
)
_SIGN_UP = pytest.mark.needs(
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins", "setting:CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN"
)


def _token(bot_id: str, uniq: Callable[[str], str]) -> str:
    return f"{bot_id}:{uniq('secret')}"


def _webhooks(fake: FakeTelegram, token: str) -> list[dict[str, Any]]:
    return [hook for hook in fake.webhooks if hook["token"] == token]


def _own_door(stack: TaiStack, bot_id: str, token: str) -> dict[str, Any]:
    """The webhook a connected bot is given: its own door on this deployment, under the deployment's key."""
    return {
        "token": token,
        "url": f"{stack.origin(stack.port_b)}{telegram_inbound_path(bot_id)}",
        "secret_token": stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"],
        "allowed_updates": ["message", "callback_query", "message_reaction"],
    }


async def _pasted(api: ApiClient, token: str) -> dict[str, Any]:
    return await start_connect(api, _CONNECTOR, way="paste", fields={"bot_token": token})


async def test_a_pasted_token_connects_its_bot_to_the_bots_own_door(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    bot_id = fresh_digits(10)
    token = _token(bot_id, uniq)

    made = await _pasted(api, token)

    assert (made["account_identity"], made["details"]) == (bot_id, {"username": f"e2e_{bot_id}_bot"}), made
    assert _webhooks(fake_telegram, token) == [_own_door(stack, bot_id, token)]

    renewed = _token(bot_id, uniq)
    remade = await reconnect(stack.api(port=stack.port_b), made["connection_id"], {"bot_token": renewed})
    assert (remade["connection_id"], remade["state"]) == (made["connection_id"], "connected"), remade
    assert _webhooks(fake_telegram, renewed) == [_own_door(stack, bot_id, renewed)]
    assert fake_telegram.calls.named("deleteWebhook", token) == []

    ended = await api.delete(f"/api/connections/{made['connection_id']}")
    assert ended["vendor_revocation"] == "skipped", ended
    assert len(fake_telegram.calls.named("deleteWebhook", renewed)) == 1
    assert bot_id not in await connected_accounts(api, _CONNECTOR)

    anew = await _pasted(api, renewed)
    assert (anew["account_identity"], anew["state"]) == (bot_id, "connected"), anew
    assert anew["connection_id"] != made["connection_id"]
    assert _webhooks(fake_telegram, renewed) == [_own_door(stack, bot_id, renewed)] * 2


@pytest.mark.parametrize("call", ["getMe", "setWebhook"])
async def test_what_telegram_refuses_refuses_the_connect(
    call: str, media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    bot_id = fresh_digits(10)
    token = _token(bot_id, uniq)
    fake_telegram.calls.answers[call, token] = _UNAUTHORIZED

    refused = await refused_connect(api, _CONNECTOR, "paste", {"bot_token": token})

    assert refused == (400, f"{await display_name(api, _CONNECTOR)}: Unauthorized")
    assert bot_id not in await connected_accounts(api, _CONNECTOR)


async def test_a_passing_fault_of_telegram_is_not_the_tokens_refusal(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    bot_id = fresh_digits(10)
    token = _token(bot_id, uniq)
    fake_telegram.calls.answers["getMe", token] = _BAD_GATEWAY

    raised = "telegram getMe rejected the pasted token: error_code=502 description='Bad Gateway'"
    await assert_connect_fails(stack, _CONNECTOR, "paste", {"bot_token": token}, logged=raised)

    assert bot_id not in await connected_accounts(api, _CONNECTOR)
    del fake_telegram.calls.answers["getMe", token]
    assert (await _pasted(api, token))["account_identity"] == bot_id


@pytest.mark.needs("setting:tool:ask", "setting:tool:notify_user", "setting:seeded-access-control")
async def test_a_send_as_no_bot_names_the_setting_of_the_default_one(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, root = media_bridge_stack
    text = uniq("from-no-bot")

    async with stack.mcp(port=stack.port_a, auth=root) as mcp:
        for tool, words in (("ask", {"question": text}), ("notify_user", {"message": text})):
            refused = await mcp.call_tool(tool, {**words, "channel": "telegram"}, raise_on_error=False)
            assert refused.is_error, tool
            assert "CHANNEL_TELEGRAM_DEFAULT_CONNECTION" in tool_content_text(refused), tool

    assert fake_telegram.sends_matching(text) == []


async def _sent_as(fake: FakeTelegram, token: str, text: str) -> dict[str, Any]:
    """The one message carrying ``text`` the bot of ``token`` sent, once it is there."""

    async def sent() -> list[dict[str, Any]]:
        return [message for message in fake.sends_matching(text) if message["token"] == token]

    (message,) = await wait_for_async(sent, deadline=12.0, message=f"the bot never sent {text!r}")
    return message


async def _status_of_unsent_body(stack: TaiStack, path: str, secret: str, length: int) -> int:
    """The status the door at ``path`` answers a post of ``length`` bytes with while none of them is sent."""
    url = urlsplit(stack.origin(stack.port_b))
    reader, writer = await asyncio.open_connection(url.hostname, url.port)
    try:
        head = (
            f"POST {path} HTTP/1.1",
            f"Host: {url.netloc}",
            "Content-Type: application/json",
            f"Content-Length: {length}",
            f"X-Telegram-Bot-Api-Secret-Token: {secret}",
        )
        writer.write("\r\n".join((*head, "", "")).encode())
        await writer.drain()
        answer = await asyncio.wait_for(reader.readline(), timeout=10.0)
    finally:
        writer.close()
    return int(answer.split()[1])


@_ANSWERING
async def test_each_bots_door_answers_as_that_bot(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    secret = stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"]
    api = stack.api(port=stack.port_a)
    chat_id = fresh_digits(9)
    # The same update, number and all, reaches both bots: each has it as its own.
    text = uniq("to-both-bots")
    update = fake_telegram.build_inbound_text(secret=secret, chat_id=chat_id, text=text)
    forged = SignedInbound(
        headers={**update.headers, "X-Telegram-Bot-Api-Secret-Token": f"{secret}-other"}, body=update.body
    )
    for bot_id in (fresh_digits(10), fresh_digits(10)):
        token = _token(bot_id, uniq)
        door = telegram_inbound_path(bot_id)

        async def ended(posted: SignedInbound, door: str = door) -> str:
            return await telegram_status(stack, door, posted)

        refused = await post_inbound(stack, door, forged)
        assert (refused.status_code, refused.json()["error"]) == (401, "verification failed")
        assert await ended(update) == "ignored", "a bot nobody connected was served"

        connection_id = (await _pasted(api, token))["connection_id"]
        unrouted = uniq("on-no-route")
        stray = fake_telegram.build_inbound_text(secret=secret, chat_id=chat_id, text=unrouted)
        assert await ended(stray) == "ignored", "a bot with no route took a message"

        await answering_route(api, uniq, "telegram", connection_id)
        assert await ended(update) == "accepted", "an update dropped before the connect was taken for a repeat"
        assert (await _sent_as(fake_telegram, token, text))["chat_id"] == chat_id

        file_id, caption = uniq("photo"), uniq("captioned")
        fake_telegram.media[file_id] = MediaBlob(body=TINY_PNG, content_type="image/png")
        photo = fake_telegram.build_inbound_photo(secret=secret, chat_id=chat_id, file_id=file_id, caption=caption)
        assert await ended(photo) == "accepted"
        assert (await _sent_as(fake_telegram, token, caption))["chat_id"] == chat_id
        resolved = [call for call in fake_telegram.calls.named("getFile") if call.payload["file_id"] == file_id]
        fetched = [call for call in fake_telegram.calls.named("downloadFile") if call.payload["file_path"] == file_id]
        assert [call.credential for call in (*resolved, *fetched)] == [token, token]
        assert fake_telegram.sends_matching(unrouted) == []
    assert len(fake_telegram.sends_matching(text)) == 2


@_ANSWERING
@pytest.mark.needs("kind:storage", "setting:MEDIA_INGEST_MAX_IMAGE_BYTES=8192")
async def test_a_bots_own_limit_refuses_a_picture_the_installations_takes(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    bot_id, chat_id = fresh_digits(10), fresh_digits(9)
    connection_id = (await _pasted(api, _token(bot_id, uniq)))["connection_id"]
    await answering_route(api, uniq, "telegram", connection_id)

    async def post_picture() -> None:
        file_id = uniq("photo")
        fake_telegram.media[file_id] = MediaBlob(body=TINY_PNG, content_type="image/png")
        photo = fake_telegram.build_inbound_photo(
            secret=stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"], chat_id=chat_id, file_id=file_id
        )
        answer = await post_inbound(stack, telegram_inbound_path(bot_id), photo)
        assert answer.status_code == 200, answer.text

    def said() -> list[str]:
        return [sent["text"] for sent in fake_telegram.sent if sent["chat_id"] == chat_id]

    await assert_own_image_limit_counts(api, connection_id, post_picture, said)


async def test_a_bots_door_bounds_an_update_once_its_secret_is_right(
    media_bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    secret = stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"]
    door = telegram_inbound_path(fresh_digits(10))

    assert await _status_of_unsent_body(stack, door, uniq("another-secret"), _UPDATE_BYTES_MAX + 1) == 401
    over = SignedInbound(
        headers={"content-type": "application/json", "X-Telegram-Bot-Api-Secret-Token": secret},
        body=b"x" * (_UPDATE_BYTES_MAX + 1),
    )
    refused = await post_inbound(stack, door, over)
    assert (refused.status_code, refused.json()["error"]) == (413, "payload too large")


@_ANSWERING
async def test_a_turn_at_work_shows_as_its_conversations_bot(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    bot_id, chat_id = fresh_digits(10), fresh_digits(9)
    token, held = _token(bot_id, uniq), uniq("held")
    connection_id = (await _pasted(api, token))["connection_id"]
    runs_as, _key = await mint_admin_key(api, uniq)

    async def shown() -> list[str]:
        """The token of each working signal the chat was shown."""
        signals = fake_telegram.calls.named("sendChatAction")
        return [call.credential for call in signals if str(call.payload["chat_id"]) == chat_id]

    async with recording_route(
        api,
        uniq("held-route").replace("_", "-"),
        channel="telegram",
        connection_id=connection_id,
        target_kind="tool",
        target_name="e2e_hold_until_released",
        runs_as=runs_as,
        start_expr={"content": f'{{key: "{held}"}}'},
    ):
        try:
            update = fake_telegram.build_inbound_text(
                secret=stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"], chat_id=chat_id, text="go"
            )
            assert await telegram_status(stack, telegram_inbound_path(bot_id), update) == "accepted"
            await wait_for_async(shown, deadline=12.0, message="the chat was shown no working signal")
        finally:
            stack.infra.redis.release(held)

        async def answered() -> list[dict[str, Any]]:
            return [message for message in fake_telegram.sent if message["chat_id"] == chat_id]

        (answer,) = await wait_for_async(answered, deadline=12.0, message="the released turn never answered")
        assert (answer["token"], answer["text"]) == (token, "released")
        assert set(await shown()) == {token}


@_ANSWERING
async def test_a_send_telegram_refuses_leaves_the_connection_as_it_was(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    bot_id = fresh_digits(10)
    token = _token(bot_id, uniq)
    made = await _pasted(api, token)
    route = await answering_route(api, uniq, "telegram", made["connection_id"])
    fake_telegram.calls.answers["sendMessage", token] = _BLOCKED

    update = fake_telegram.build_inbound_text(
        secret=stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"], chat_id=fresh_digits(9), text=uniq("unsendable")
    )
    assert await telegram_status(stack, telegram_inbound_path(bot_id), update) == "accepted"

    assert (await wait_failed_reply(api, route))["delivery_status"] == "failed"
    assert fake_telegram.calls.named("sendMessage", token) != []
    view = await connection_view(api, made["connection_id"])
    assert (view["state"], view["state_text"]) == ("connected", None), view


class _SignUp:
    """One person's sign-up: the page they opened, its ticket, and their chat with the manager bot."""

    def __init__(self, stack: TaiStack, fake: FakeTelegram, authorize_url: str, page: str) -> None:
        self.stack = stack
        self.fake = fake
        self.flow = flow_of(authorize_url)
        self.page = page
        found = re.search(r'data-ticket="([^"]+)"', page)
        assert found is not None, page
        self.ticket = found[1]
        self.chat_id = fresh_digits(9)
        self.secret = stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"]

    @classmethod
    async def opened(cls, stack: TaiStack, fake: FakeTelegram, authorize_url: str) -> _SignUp:
        page = await opened_page(authorize_url)
        assert (page.status_code, page.headers["cache-control"]) == (200, "no-store"), page.text
        return cls(stack, fake, authorize_url, page.text)

    @classmethod
    async def created(cls, stack: TaiStack, fake: FakeTelegram, api: ApiClient, bot_id: str, token: str) -> _SignUp:
        """A connect's sign-up whose chat has created the bot ``bot_id`` of ``token``."""
        signup = await cls.opened(stack, fake, (await start_connect(api, _CONNECTOR, way="signup"))["authorize_url"])
        assert await signup.starts() == "accepted"
        assert await signup.creates(bot_id, f"made_{bot_id}_bot") == "accepted"
        fake.managed_bots[bot_id] = token
        return signup

    async def step(self) -> dict[str, Any]:
        """What the page reads of the ticket."""
        return await self.stack.api(port=self.stack.port_a).get(f"{_DOORS}/signup/status/{self.ticket}")

    async def _told(self, update: SignedInbound) -> str:
        """Have Telegram post the chat's ``update`` to the manager bot's door; what the door made of it."""
        return await telegram_status(self.stack, f"{_DOORS}/manager", update)

    async def says(self, text: str) -> str:
        return await self._told(self.fake.build_inbound_text(secret=self.secret, chat_id=self.chat_id, text=text))

    async def starts(self) -> str:
        return await self._told(
            self.fake.build_manager_start(secret=self.secret, chat_id=self.chat_id, ticket=self.ticket)
        )

    async def creates(self, bot_id: str, username: str) -> str:
        return await self._told(
            self.fake.build_managed_bot_created(
                secret=self.secret, chat_id=self.chat_id, bot_id=bot_id, username=username
            )
        )

    def answers(self) -> list[dict[str, Any]]:
        """What the chat was written, each with the token it was written under."""
        return [
            {name: sent[name] for name in ("token", "text", "reply_markup")}
            for sent in self.fake.sent
            if sent["chat_id"] == self.chat_id
        ]

    async def ends(self, api: ApiClient) -> tuple[int, dict[str, Any]]:
        """Go on to the callback page as the page does: the completion's status and body."""
        return await complete(api, {"code": self.ticket, "state": self.flow["state"]})


@_SIGN_UP
async def test_a_bot_created_in_the_manager_bots_chat_is_connected_and_reconnected(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api_a, api_b = stack.api(port=stack.port_a), stack.api(port=stack.port_b)
    manager = stack.config.env["CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN"]
    manager_username = f"e2e_{manager.partition(':')[0]}_bot"
    started = await start_connect(api_a, _CONNECTOR, way="signup")
    assert started["authorize_url"].startswith(f"{stack.origin(stack.port_a)}{_DOORS}/signup?"), started

    signup = await _SignUp.opened(stack, fake_telegram, started["authorize_url"])

    assert signup.flow["operation"] == "connect"
    assert f"https://t.me/{manager_username}?start={signup.ticket}" in signup.page
    assert [call.payload for call in fake_telegram.calls.named("setMySettings", manager)] == [{"can_manage_bots": True}]
    manager_door = {
        "token": manager,
        "url": f"{stack.origin(stack.port_b)}{_DOORS}/manager",
        "secret_token": signup.secret,
        "allowed_updates": ["message"],
    }
    assert _webhooks(fake_telegram, manager) == [manager_door]
    assert await signup.step() == {"step": "opened"}

    assert await signup.starts() == "accepted"
    assert await signup.step() == {"step": "started"}
    bot_id, username = fresh_digits(10), uniq("made")
    assert await signup.creates(bot_id, username) == "accepted"
    assert await signup.step() == {"step": "created", "username": username}
    host = urlsplit(stack.origin(stack.port_b)).hostname
    assert signup.answers() == [
        {
            "token": manager,
            "text": f"Tap the button to create your bot. It connects to {host} when Telegram confirms it.",
            "reply_markup": {
                "keyboard": [[{"text": "Create my bot", "request_managed_bot": {"request_id": 1}}]],
                "one_time_keyboard": True,
                "resize_keyboard": True,
            },
        },
        {
            "token": manager,
            "text": f"Your bot @{username} is created. Back in your browser, the connect finishes by itself.",
            "reply_markup": {"remove_keyboard": True},
        },
    ]

    token = _token(bot_id, uniq)
    fake_telegram.managed_bots[bot_id] = token
    status, ended = await signup.ends(api_b)
    assert (status, ended["kind"]) == (200, "success"), ended
    made = await connection_view(api_a, ended["connection_id"])
    assert (made["way"], made["account_identity"]) == ("signup", bot_id), made
    assert made["details"] == {"username": username}
    assert _webhooks(fake_telegram, token) == [_own_door(stack, bot_id, token)]

    # The reconnect takes the token the bot has now, with no word in the chat.
    rotated = _token(bot_id, uniq)
    fake_telegram.managed_bots[bot_id] = rotated
    reopened = await reconnect(api_b, made["connection_id"])
    again = await _SignUp.opened(stack, fake_telegram, reopened["authorize_url"])
    assert again.flow["operation"] == "reconnect"
    assert "https://t.me/" not in again.page
    status, ended = await again.ends(api_a)
    assert (status, ended.get("connection_id")) == (200, made["connection_id"]), ended
    assert _webhooks(fake_telegram, rotated) == [_own_door(stack, bot_id, rotated)]
    assert len(fake_telegram.calls.named("setMySettings", manager)) == 1, "a bot that manages bots was set up again"
    assert _webhooks(fake_telegram, manager) == [manager_door] * 2

    # Another bot created under the reconnect's ticket is not the connection's.
    reopened = await reconnect(api_a, made["connection_id"])
    strayed = await _SignUp.opened(stack, fake_telegram, reopened["authorize_url"])
    other_id = fresh_digits(10)
    fake_telegram.managed_bots[other_id] = _token(other_id, uniq)
    assert await strayed.starts() == "accepted"
    assert await strayed.creates(other_id, uniq("another")) == "accepted"
    status, ended = await strayed.ends(api_b)
    assert (status, ended.get("connection_id")) == (200, made["connection_id"]), ended
    kept = await connection_view(api_a, made["connection_id"])
    assert (kept["account_identity"], kept["details"]) == (bot_id, {"username": username}), kept
    assert _webhooks(fake_telegram, fake_telegram.managed_bots[other_id]) == []

    # Entering the bot's own token connects it no second time.
    already = await refused_connect(api_b, _CONNECTOR, "paste", {"bot_token": rotated})
    assert already == (409, f"{bot_id} is already connected")
    let_go = await api_b.delete(f"/api/connections/{made['connection_id']}")
    assert let_go["vendor_revocation"] == "skipped", let_go
    assert len(fake_telegram.calls.named("deleteWebhook", rotated)) == 1


@_SIGN_UP
async def test_a_connected_bot_is_connected_once_and_keeps_its_webhook(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    bot_id = fresh_digits(10)
    token, another = _token(bot_id, uniq), _token(bot_id, uniq)
    made = await _pasted(api, token)
    already = f"{bot_id} is already connected"

    assert await refused_connect(api, _CONNECTOR, "paste", {"bot_token": another}) == (409, already)
    signup = await _SignUp.created(stack, fake_telegram, api, bot_id, another)
    assert await signup.ends(api) == (400, {"kind": "failed", "reason": already})

    assert _webhooks(fake_telegram, token) == [_own_door(stack, bot_id, token)]
    assert _webhooks(fake_telegram, another) == []
    for named in (token, another):
        assert fake_telegram.calls.named("deleteWebhook", named) == []
    assert (await connected_accounts(api, _CONNECTOR)).count(bot_id) == 1
    assert (await connection_view(api, made["connection_id"]))["state"] == "connected"


@_SIGN_UP
async def test_a_sign_up_that_made_no_bot_connects_nothing(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    before = await connected_accounts(api, _CONNECTOR)
    started = await start_connect(api, _CONNECTOR, way="signup")
    signup = await _SignUp.opened(stack, fake_telegram, started["authorize_url"])

    # Neither a chat's plain word, a ticket nobody minted nor a bot created in a chat with none moves the ticket on.
    assert await signup.says("hello") == "ignored"
    assert await signup.says("/start no-such-ticket") == "ignored"
    assert await signup.creates(fresh_digits(10), "stray_bot") == "ignored"
    assert await signup.step() == {"step": "opened"}
    assert signup.answers() == []
    assert await signup.starts() == "accepted"

    # A second sign-up started in the same chat takes the chat over: the bot created there is the second one's.
    started = await start_connect(api, _CONNECTOR, way="signup")
    second = await _SignUp.opened(stack, fake_telegram, started["authorize_url"])
    second.chat_id = signup.chat_id
    username = uniq("made")
    assert await second.starts() == "accepted"
    assert await second.creates(fresh_digits(10), username) == "accepted"
    assert await second.step() == {"step": "created", "username": username}
    assert await signup.step() == {"step": "started"}

    assert await signup.ends(api) == (400, {"kind": "failed", "reason": _NOT_FINISHED})
    assert await connected_accounts(api, _CONNECTOR) == before


@_SIGN_UP
async def test_the_sign_up_doors_refuse_what_names_no_sign_up(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)

    page = await opened_page(f"{stack.origin(stack.port_a)}{_DOORS}/signup")
    assert _NOT_FINISHED in page.text
    assert "data-ticket" not in page.text
    assert await refusal_of(api, "GET", f"{_DOORS}/signup/status/no-such-ticket") == (404, "the link expired")
    forged = fake_telegram.build_inbound_text(secret="another-secret", chat_id=fresh_digits(9), text="/start x")
    refused = await post_inbound(stack, f"{_DOORS}/manager", forged)
    assert (refused.status_code, refused.json()["error"]) == (401, "verification failed")


@_SIGN_UP
async def test_the_sign_up_page_offers_no_link_where_telegram_refuses_the_manager_bot(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram
) -> None:
    stack, _root = media_bridge_stack
    started = await start_connect(stack.api(port=stack.port_a), _CONNECTOR, way="signup")
    refused = "getMe", stack.config.env["CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN"]
    fake_telegram.calls.answers[refused] = _UNAUTHORIZED
    try:
        page = await opened_page(started["authorize_url"])
    finally:
        del fake_telegram.calls.answers[refused]
    assert _NOT_FINISHED in page.text
    assert "data-ticket" not in page.text
    assert "https://t.me/" not in page.text


@_SIGN_UP
@_ANSWERING
@pytest.mark.needs("process:restart")
async def test_a_deployment_with_no_manager_bot_and_no_recipient_serves_its_bots(
    media_bridge_stack: tuple[TaiStack, str], fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)

    async def ways() -> list[tuple[str, str]]:
        return [(way["id"], way["label"]) for way in (await connector_directory(api))[_CONNECTOR]["ways"]]

    offered = (await connector_directory(api))[_CONNECTOR]
    assert (offered["noun"], offered["details_labels"]) == (
        {"one": "bot", "many": "bots"},
        [{"key": "username", "label": "Username"}],
    )
    by_token = ("paste", "Enter the values yourself")
    assert await ways() == [("signup", "Create a bot here"), by_token]
    bot_id = fresh_digits(10)
    created = await _SignUp.created(stack, fake_telegram, api, bot_id, _token(bot_id, uniq))
    status, ended = await created.ends(api)
    assert status == 200, ended

    secret = uniq("another-webhook-secret")
    settings = {
        "CHANNEL_TELEGRAM_WEBHOOK_SECRET": secret,
        "CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN": "",
        "CHANNEL_TELEGRAM_DEFAULT_RECIPIENT": "",
        "CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS": "",
    }
    with deployment_settings(stack, settings):
        assert await ways() == [by_token]
        assert await refused_connect(api, _CONNECTOR, "signup", {}) == (
            400,
            f"signup is not a way of connector {_CONNECTOR}",
        )

        token = _token(bot_id, uniq)
        remade = await reconnect(api, ended["connection_id"], {"bot_token": token}, way="paste")
        assert (remade["way"], remade["account_identity"], remade["state"]) == ("paste", bot_id, "connected"), remade
        (webhook,) = _webhooks(fake_telegram, token)
        assert webhook["secret_token"] == secret

        await answering_route(api, uniq, "telegram", ended["connection_id"])
        text, chat_id = uniq("with-no-recipient"), fresh_digits(9)
        update = fake_telegram.build_inbound_text(secret=secret, chat_id=chat_id, text=text)
        assert await telegram_status(stack, telegram_inbound_path(bot_id), update) == "accepted"
        assert (await _sent_as(fake_telegram, token, text))["chat_id"] == chat_id


@pytest.mark.backendless
@pytest.mark.needs("setting:notifications-router")
async def test_a_token_telegram_refuses_is_found_by_the_probe(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    api = channel_stack.api(port=channel_stack.port_a)
    bot_id = fresh_digits(10)
    token = _token(bot_id, uniq)
    made = await _pasted(api, token)

    fake_telegram.calls.answers["getMe", token] = _UNAUTHORIZED
    await told_out_of_use(api, made["connection_id"], "Unauthorized")

    renewed = _token(bot_id, uniq)
    remade = await reconnect(api, made["connection_id"], {"bot_token": renewed})
    assert (remade["state"], remade["state_text"]) == ("connected", None), remade
