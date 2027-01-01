"""A session's ask on the channels, in one of its two frames.

Telegram, Slack and WhatsApp draw the form their own way. Twilio, which draws none, is sent the link frame: the question
and the address of the session's page. A channel that refuses the form at its send is sent the link frame in its place,
within the ask's one send record; a form no channel draws goes as the link at once. In either frame the ask is answered
with the form's typed values, and the turn's reply goes back to the sender. What the sender writes under the link is the
route's next message; under a free ask, which goes as a text ask, it is the answer.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import pytest

from tai42_e2e.api_routes import route_opened_session
from tai42_e2e.channel_doors import (
    SLACK_INBOUND_PATH,
    TWILIO_INBOUND_PATH,
    WHATSAPP_INBOUND_PATH,
    post_inbound,
    telegram_inbound_path,
    telegram_status,
)
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import SLACK_TEAM, FakeSlack, FakeTelegram, FakeTwilio, FakeWhatsApp
from tai42_e2e.channel_stubs.receipts import ReceiptDoor
from tai42_e2e.connections import account_connection, start_connect
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.manifests import (
    BRIDGE_TWILIO_FROM,
    BRIDGE_WHATSAPP_PHONE_ID,
    TELEGRAM_BOT_ID,
    channel_account_fields,
)
from tai42_e2e.pending_asks import pending_ids
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.recorded_sends import RecordsSends, wait_one_send
from tai42_e2e.session_log import event, events_named, input_ids
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.webchat import WebChatClient

pytestmark = [
    pytest.mark.leg("mock", "telegram", "slack", "twilio", "whatsapp"),
    pytest.mark.needs(
        "kind:identity",
        "store:redis",
        "setting:agent-kind:e2e-fake-kind",
        "setting:conversations:redis",
        "setting:seeded-access-control",
        "setting:tool:ask",
    ),
]

_TELEGRAM = pytest.mark.needs(
    "kind:channels:telegram", "helper:channel-fake:telegram", "setting:CHANNEL_TELEGRAM_WEBHOOK_SECRET"
)
_SLACK = pytest.mark.needs("kind:channels:slack", "helper:channel-fake:slack", "setting:CHANNEL_SLACK_SIGNING_SECRET")
_TWILIO = pytest.mark.needs("kind:channels:twilio", "helper:channel-fake:twilio")
_WHATSAPP = pytest.mark.needs(
    "kind:channels:whatsapp", "helper:channel-fake:whatsapp", "setting:CHANNEL_WHATSAPP_APP_SECRET"
)
_EVERY_VENDOR = pytest.mark.parametrize(
    "channel",
    [
        pytest.param("telegram", marks=_TELEGRAM),
        pytest.param("slack", marks=_SLACK),
        pytest.param("whatsapp", marks=_WHATSAPP),
        pytest.param("twilio", marks=_TWILIO),
    ],
)

_SCHEMA = {"type": "object", "properties": {"name": {"type": "string", "title": "Name"}}, "required": ["name"]}

#: A form with a form inside, which no channel draws.
_NESTED_SCHEMA = {"type": "object", "properties": {"person": _SCHEMA}, "required": ["person"]}

#: A label for the button that opens the form longer than Slack's button and WhatsApp's each draw.
_OVERLONG_LABEL = "Open the form " * 6


@dataclass(frozen=True)
class _Vendors:
    """The booted deployment and the stub of each vendor its channels send to."""

    stack: TaiStack
    telegram: FakeTelegram
    slack: FakeSlack
    twilio: FakeTwilio
    whatsapp: FakeWhatsApp

    @property
    def origin(self) -> str:
        """The deployment's public address."""
        return self.stack.origin(self.stack.port_b)

    @property
    def api(self) -> ApiClient:
        """The seeded root's client, whose connections the channels' accounts are."""
        return self.stack.api(self.stack.port_b)

    def fake(self, channel: str) -> RecordsSends:
        fakes: dict[str, RecordsSends] = {
            "telegram": self.telegram,
            "slack": self.slack,
            "twilio": self.twilio,
            "whatsapp": self.whatsapp,
        }
        return fakes[channel]


@pytest.fixture
def vendors(
    media_bridge_stack: tuple[TaiStack, str],
    fake_telegram: FakeTelegram,
    fake_slack: FakeSlack,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> _Vendors:
    """The deployment with every stub's records cleared, WhatsApp's receipts posted nowhere."""
    for fake in (fake_telegram, fake_slack, fake_twilio, fake_whatsapp):
        fake.reset()
    return _Vendors(media_bridge_stack[0], fake_telegram, fake_slack, fake_twilio, fake_whatsapp)


@dataclass(frozen=True)
class _Sender:
    """A person writing on a channel: the account they write to, its door's path, and what they write, signed as the
    vendor posts it."""

    account: str
    path: str
    writes: Callable[[str, dict[str, Any] | None], SignedInbound]

    async def post(self, stack: TaiStack, text: str, *, under: dict[str, Any] | None = None) -> None:
        """Post ``text`` at the channel's door, taken in: a reply to the message ``under``, where the vendor's chats
        hold replies."""
        taken = await post_inbound(stack, self.path, self.writes(text, under))
        assert taken.is_success, taken.text


@dataclass(frozen=True)
class _Asked:
    """A route-opened session waiting on its turn's ask, who asked it, and the one message they were sent of it."""

    route: str
    session_id: str
    ask_id: str
    expiry_at: datetime
    question: str
    sender: _Sender
    sent: dict[str, Any]


def _sender(
    vendors: _Vendors, channel: str, *, telegram_bot: str = TELEGRAM_BOT_ID, telegram_chat: str | None = None
) -> _Sender:
    """A new person on ``channel``, whose chat no recipient list names. On Telegram they write to ``telegram_bot`` in
    ``telegram_chat``, a private chat of their own where none is named."""
    env = vendors.stack.config.env
    if channel == "telegram":
        chat_id = telegram_chat or fresh_digits(10)
        secret = env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"]

        def on_telegram(text: str, under: dict[str, Any] | None) -> SignedInbound:
            if under is None:
                return vendors.telegram.build_inbound_text(secret=secret, chat_id=chat_id, text=text)
            return vendors.telegram.build_inbound(
                secret=secret, chat_id=chat_id, reply_to_message_id=under["message_id"], text=text
            )

        return _Sender(telegram_bot, telegram_inbound_path(telegram_bot), on_telegram)
    if channel == "slack":
        conversation = f"C0{uuid.uuid4().hex[:8].upper()}"

        def on_slack(text: str, under: dict[str, Any] | None) -> SignedInbound:
            return vendors.slack.build_inbound(
                signing_secret=env["CHANNEL_SLACK_SIGNING_SECRET"],
                channel=conversation,
                thread_ts="1700000000.000100" if under is None else under["ts"],
                text=text,
                event_id=f"Ev{uuid.uuid4().hex}",
            )

        return _Sender(SLACK_TEAM, SLACK_INBOUND_PATH, on_slack)
    if channel == "whatsapp":
        wa_id = fresh_digits(13)

        def on_whatsapp(text: str, _under: dict[str, Any] | None) -> SignedInbound:
            return vendors.whatsapp.build_inbound(
                app_secret=env["CHANNEL_WHATSAPP_APP_SECRET"],
                phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
                wa_id=wa_id,
                text=text,
            )

        return _Sender(BRIDGE_WHATSAPP_PHONE_ID, WHATSAPP_INBOUND_PATH, on_whatsapp)
    number = f"+1650{fresh_digits(7)}"

    def by_sms(text: str, _under: dict[str, Any] | None) -> SignedInbound:
        return vendors.twilio.build_inbound(
            auth_token=channel_account_fields("twilio")["auth_token"],
            public_url=f"{vendors.origin}{TWILIO_INBOUND_PATH}",
            twilio_number=BRIDGE_TWILIO_FROM,
            human_number=number,
            text=text,
        )

    return _Sender(BRIDGE_TWILIO_FROM, TWILIO_INBOUND_PATH, by_sms)


@asynccontextmanager
async def _asking_route(
    api: ApiClient, uniq: Callable[[str], str], channel: str, tool: str, asks: dict[str, Any], **account: str
) -> AsyncIterator[str]:
    """A route on ``channel``'s ``account`` whose session's turns call ``tool`` with ``asks``; deleted on exit."""
    runs_as, _token = await mint_admin_key(api, uniq)
    agent = await template(api, uniq, tools=[tool], kind_settings={"call_tool": tool, "call_arguments": asks})
    async with recording_route(
        api,
        uniq("frames-route").replace("_", "-"),
        channel=channel,
        target_kind="agent",
        target_name=agent,
        runs_as=runs_as,
        **account,
    ) as route:
        yield route


@asynccontextmanager
async def _asked(
    vendors: _Vendors,
    uniq: Callable[[str], str],
    channel: str,
    *,
    tool: str = "ask",
    telegram_bot: str = TELEGRAM_BOT_ID,
    telegram_chat: str | None = None,
    **words: Any,
) -> AsyncIterator[_Asked]:
    """A route on ``channel`` whose session's first turn asks a form by ``tool``, with the ask's other arguments
    ``words``, a new sender's message in: the session waiting on the ask, once the sender was sent it.
    On Telegram the message is said to ``telegram_bot``, in ``telegram_chat``. The session is closed on exit."""
    api = vendors.api
    question = uniq("form-question")
    asks = {"question": question, "answer_format": "form", "schema": _SCHEMA, **words}
    sender = _sender(vendors, channel, telegram_bot=telegram_bot, telegram_chat=telegram_chat)
    connection_id = await account_connection(api, channel, sender.account)
    async with _asking_route(api, uniq, channel, tool, asks, connection_id=connection_id) as route:
        await sender.post(vendors.stack, "go")
        session_id = await route_opened_session(api, route)
        try:
            ask = (await event(api, session_id, "ask"))["data"]
            sent = await wait_one_send(vendors.fake(channel), question)
            await state(api, session_id, "waiting")
            expiry_at = datetime.fromisoformat(ask["expiry_at"])
            yield _Asked(route, session_id, str(ask["ask_id"]), expiry_at, question, sender, sent)
        finally:
            await close(api, session_id)


async def _send_record(api: ApiClient, asked: _Asked) -> dict[str, Any]:
    """What the ask's one send record holds of the ask."""
    found = await api.get(f"/api/conversations/{asked.route}/messages/search?{urlencode({'q': asked.question})}")
    (record,) = [item for item in found["items"] if item.get("sent_by") == "ask"]
    assert record["ask"]["interaction_id"] == asked.ask_id
    return record["ask"]


async def _delivery_attempts(api: ApiClient, asked: _Asked) -> int:
    """The attempts the ask's one send record counts."""
    return int((await _send_record(api, asked))["attempts"])


async def _replied_answer(vendors: _Vendors, channel: str, needle: str) -> Any:
    """The answer the turn went on with, as its reply carrying ``needle`` tells the sender."""
    replied = await wait_one_send(vendors.fake(channel), needle, deadline=30.0)
    result = json.loads(replied["body" if channel in ("twilio", "whatsapp") else "text"])
    assert result["ok"] is True, result
    return result["result"]["answer"]


async def _answered(
    vendors: _Vendors, uniq: Callable[[str], str], channel: str, asked: _Asked, *, nested: bool = False
) -> None:
    """Answer the ask at the answer door: the turn takes the typed values, and its reply goes to the sender."""
    name = uniq("name")
    answer: dict[str, Any] = {"person": {"name": name}} if nested else {"name": name}
    await vendors.api.post(f"/api/interactions/{asked.ask_id}/answer", json={"answer": answer})
    assert await _replied_answer(vendors, channel, name) == answer


def _card_url(vendors: _Vendors, asked: _Asked) -> str:
    """The address of the session's page, where its question card is."""
    return f"{vendors.origin}/sessions/{asked.session_id}"


@_TELEGRAM
async def test_telegram_is_sent_the_form_as_a_web_app_button(vendors: _Vendors, uniq: Callable[[str], str]) -> None:
    async with _asked(vendors, uniq, "telegram") as asked:
        ((button,),) = asked.sent["reply_markup"]["inline_keyboard"]
        assert set(button) == {"text", "web_app"}
        assert button["web_app"]["url"].startswith(f"{vendors.origin}/api/interactions/callback/")
        assert await _delivery_attempts(vendors.api, asked) == 1
        await _answered(vendors, uniq, "telegram", asked)


@_SLACK
async def test_slack_is_sent_the_form_behind_a_button_that_opens_it(
    vendors: _Vendors, uniq: Callable[[str], str]
) -> None:
    async with _asked(vendors, uniq, "slack") as asked:
        (actions,) = [block for block in asked.sent["blocks"] if block["type"] == "actions"]
        (button,) = actions["elements"]
        assert button["action_id"] == "tai42_form_open"
        assert asked.ask_id in button["value"]
        assert _card_url(vendors, asked) not in asked.sent["text"]
        assert await _delivery_attempts(vendors.api, asked) == 1
        await _answered(vendors, uniq, "slack", asked)


@_WHATSAPP
async def test_whatsapp_is_sent_the_form_as_a_published_flow(vendors: _Vendors, uniq: Callable[[str], str]) -> None:
    async with _asked(vendors, uniq, "whatsapp") as asked:
        interactive = asked.sent["payload"]["interactive"]
        assert interactive["type"] == "flow"
        assert interactive["body"]["text"] == asked.question
        parameters = interactive["action"]["parameters"]
        assert parameters["flow_token"].rpartition(":")[2] == asked.ask_id
        assert parameters["flow_id"] in vendors.whatsapp.published_flows
        assert await _delivery_attempts(vendors.api, asked) == 1
        await _answered(vendors, uniq, "whatsapp", asked)


@_TWILIO
async def test_twilio_is_sent_the_link_to_the_question_card(vendors: _Vendors, uniq: Callable[[str], str]) -> None:
    async with _asked(vendors, uniq, "twilio") as asked:
        assert asked.sent["body"] == f"{asked.question}\n\nAnswer here: {_card_url(vendors, asked)}"
        assert await _delivery_attempts(vendors.api, asked) == 1
        await _answered(vendors, uniq, "twilio", asked)


@_TELEGRAM
async def test_telegram_refusing_the_form_outside_a_private_chat_is_sent_the_link(
    vendors: _Vendors, uniq: Callable[[str], str]
) -> None:
    group = f"-100{fresh_digits(10)}"
    async with _asked(vendors, uniq, "telegram", telegram_chat=group) as asked:
        assert asked.sent["chat_id"] == group
        assert asked.sent["reply_markup"] == {
            "inline_keyboard": [[{"text": "Answer", "url": _card_url(vendors, asked)}]]
        }
        tried = [
            call.payload for call in vendors.telegram.calls.named("sendMessage") if call.payload["chat_id"] == group
        ]
        assert [set(message["reply_markup"]["inline_keyboard"][0][0]) for message in tried] == [
            {"text", "web_app"},
            {"text", "url"},
        ]
        deadline = f"(Answer before {asked.expiry_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC.)"
        assert asked.sent["text"].splitlines()[-1] == deadline
        assert await _delivery_attempts(vendors.api, asked) == 2
        await _answered(vendors, uniq, "telegram", asked)


@_SLACK
async def test_slack_refusing_the_form_at_its_send_is_sent_the_link(
    vendors: _Vendors, uniq: Callable[[str], str]
) -> None:
    async with _asked(vendors, uniq, "slack", wording={"form": {"open": _OVERLONG_LABEL}}) as asked:
        assert f"Answer here: <{_card_url(vendors, asked)}>" in asked.sent["text"]
        assert [block for block in asked.sent["blocks"] if block["type"] == "actions"] == []
        assert await _delivery_attempts(vendors.api, asked) == 2
        await _answered(vendors, uniq, "slack", asked)


@_WHATSAPP
async def test_whatsapp_refusing_the_form_at_its_send_is_sent_the_link(
    vendors: _Vendors, uniq: Callable[[str], str]
) -> None:
    async with _asked(vendors, uniq, "whatsapp", wording={"form": {"open": _OVERLONG_LABEL}}) as asked:
        assert asked.sent["type"] == "text"
        assert asked.sent["body"] == f"{asked.question}\n\nAnswer here: {_card_url(vendors, asked)}"
        assert await _delivery_attempts(vendors.api, asked) == 2
        await _answered(vendors, uniq, "whatsapp", asked)


def _guide_line(asked: _Asked, vendors: _Vendors, channel: str, address: str) -> str:
    """The line the guide at ``address`` was sent on: with the question, and on WhatsApp ahead of it."""
    if channel == "whatsapp":
        (ahead,) = vendors.whatsapp.sends_matching(address)
        return str(ahead["body"])
    if channel == "slack":
        lines = [block["text"]["text"] for block in asked.sent["blocks"] if block["type"] == "section"]
    else:
        lines = asked.sent["body" if channel == "twilio" else "text"].splitlines()
    (line,) = [line for line in lines if address in line]
    return line


@_EVERY_VENDOR
async def test_a_form_no_channel_draws_goes_as_the_link_and_the_chat_stays_the_routes(
    vendors: _Vendors, uniq: Callable[[str], str], channel: str
) -> None:
    if channel == "whatsapp":
        secret = vendors.stack.config.env["CHANNEL_WHATSAPP_APP_SECRET"]
        vendors.whatsapp.receipts.door = ReceiptDoor(f"{vendors.origin}{WHATSAPP_INBOUND_PATH}", secret)
    address = f"https://example.com/{uniq('guide')}"
    guide = {"kind": "link", "url": address, "caption": "The guide"}
    async with _asked(vendors, uniq, channel, schema=_NESTED_SCHEMA, media=[guide]) as asked:
        assert _card_url(vendors, asked) in json.dumps(asked.sent)
        drawn = f"<{address}|The guide>" if channel == "slack" else f"The guide: {address}"
        assert _guide_line(asked, vendors, channel, address) == drawn
        assert await _delivery_attempts(vendors.api, asked) == 1

        said = uniq("under-the-link")
        await asked.sender.post(vendors.stack, said, under=asked.sent)
        assert asked.ask_id in await pending_ids(vendors.api)

        await _answered(vendors, uniq, channel, asked, nested=True)
        assert list(await input_ids(vendors.api, asked.session_id, 2)) == ["go", said]


@_EVERY_VENDOR
async def test_a_free_ask_is_answered_by_the_chats_own_words(
    vendors: _Vendors, uniq: Callable[[str], str], channel: str
) -> None:
    async with _asked(vendors, uniq, channel, answer_format="free", schema=None) as asked:
        assert _card_url(vendors, asked) not in json.dumps(asked.sent)
        said = uniq("in-my-own-words")
        await asked.sender.post(vendors.stack, said, under=asked.sent)

        assert await _replied_answer(vendors, channel, said) == said
        assert len(await events_named(vendors.api, asked.session_id, "input.received")) == 1


@_TELEGRAM
@pytest.mark.needs("kind:connectors")
async def test_a_question_is_its_routes_bots_and_any_member_of_its_group_answers_it(
    vendors: _Vendors, uniq: Callable[[str], str]
) -> None:
    asking, other = fresh_digits(10), fresh_digits(10)
    tokens = {bot: f"{bot}:{uniq('secret')}" for bot in (asking, other)}
    for token in tokens.values():
        await start_connect(vendors.api, "telegram", way="paste", fields={"bot_token": token})
    group, keep = f"-100{fresh_digits(10)}", uniq("keep")
    choice = {"answer_format": "select", "schema": None, "options": [keep, uniq("drop")]}
    async with _asked(vendors, uniq, "telegram", telegram_bot=asking, telegram_chat=group, **choice) as asked:
        assert asked.sent["token"] == tokens[asking]
        keyboard = asked.sent["reply_markup"]["inline_keyboard"]
        (button,) = [button for row in keyboard for button in row if button["text"] == keep]
        secret = vendors.stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"]
        question_id = asked.sent["message_id"]

        async def ended(bot: str, posted: SignedInbound) -> str:
            return await telegram_status(vendors.stack, telegram_inbound_path(bot), posted)

        def tapped() -> SignedInbound:
            return vendors.telegram.build_callback_query(
                secret=secret,
                chat_id=group,
                message_id=question_id,
                data=button["callback_data"],
                keyboard=keyboard,
                sender_id=fresh_digits(9),
            )

        quoted = vendors.telegram.build_inbound(
            secret=secret, chat_id=group, reply_to_message_id=question_id, text=keep, sender_id=fresh_digits(9)
        )
        assert [await ended(other, tapped()), await ended(other, quoted)] == ["ignored", "ignored"]
        assert asked.ask_id in await pending_ids(vendors.api)

        assert await ended(asking, tapped()) == "forwarded"
        assert await _replied_answer(vendors, "telegram", keep) == keep
        acknowledged = [call.credential for call in vendors.telegram.calls.named("answerCallbackQuery")]
        assert acknowledged == [tokens[other], tokens[asking]]


@_TWILIO
@pytest.mark.needs("probe-tools")
async def test_the_link_of_a_sensitive_ask_is_recorded_as_one(vendors: _Vendors, uniq: Callable[[str], str]) -> None:
    async with _asked(vendors, uniq, "twilio", tool="e2e_sensitive_ask") as asked:
        assert _card_url(vendors, asked) in asked.sent["body"]
        assert (await _send_record(vendors.api, asked))["sensitive"] is True


@pytest.mark.needs("kind:channels:web")
async def test_the_web_channel_draws_a_form_the_vendors_refuse(vendors: _Vendors, uniq: Callable[[str], str]) -> None:
    question, name = uniq("web-question"), uniq("name")
    asks = {
        "question": question,
        "answer_format": "form",
        "schema": _SCHEMA,
        "wording": {"form": {"open": _OVERLONG_LABEL}},
    }
    site = uniq("frames-site").replace("_", "-")
    async with _asking_route(vendors.api, uniq, "web", "ask", asks, our_identity=site) as route:
        store = vendors.stack.resources.redis_url
        web, page = await WebChatClient.open_page(vendors.origin, site, store_url=store)
        assert page.status_code == 200, page.text
        said = await web.send("go")
        assert said.status_code == 200, said.text
        session_id = await route_opened_session(vendors.api, route)
        try:
            _event, asked = (await web.frames(until=lambda name, _data: name == "chat.question", deadline=30.0))[-1]
            assert (asked["question"], asked["answer_format"]) == (question, "form")
            assert asked["schema"] == _SCHEMA
            assert "callback_url" not in asked

            answered = await web.answer(asked["interaction_id"], {"name": name})
            assert answered.status_code == 200, answered.text
            replies = await web.frames(
                until=lambda event, data: event == "chat.message" and data["direction"] == "out", deadline=30.0
            )
            assert json.loads(replies[-1][1]["text"])["result"]["answer"] == {"name": name}
        finally:
            await close(vendors.api, session_id)
