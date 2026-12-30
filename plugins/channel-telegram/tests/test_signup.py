"""The sign-up way's routes: the page as drawn, each step the status tells, and the manager bot's door."""

from __future__ import annotations

import html
import json
import re
from typing import Any

import httpx
import pytest
from starlette.responses import Response
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.settings import reset_all_settings

from tai42_channel_telegram.signup import manager, signup_page, signup_status
from tai42_channel_telegram.signup_page import NOT_FINISHED
from tai42_channel_telegram.signup_store import open_ticket, read_ticket, record_created_bot, start_in_chat

from .conftest import make_request

_MANAGER_TOKEN = "999:manager-token"
_SECRET = {"X-Telegram-Bot-Api-Secret-Token": "s3cret_token"}
_CREATED = {"bot": {"id": 222, "is_bot": True, "first_name": "Alice", "username": "alice_bot"}}


@pytest.fixture(autouse=True)
def manager_env(monkeypatch: pytest.MonkeyPatch, fake_redis) -> None:
    monkeypatch.setenv("CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN", _MANAGER_TOKEN)
    reset_all_settings()


@pytest.fixture
def telegram(http_recorder):
    """Telegram answering for the manager bot, whose managing of bots is off until a test turns it on."""
    http_recorder.can_manage_bots = False

    def responder(request: httpx.Request) -> httpx.Response:
        bot = {"id": 999, "username": "acme_manager_bot", "can_manage_bots": http_recorder.can_manage_bots}
        return httpx.Response(200, json={"ok": True, "result": bot if request.url.path.endswith("/getMe") else True})

    http_recorder.responder = responder
    return http_recorder


def _calls(http_recorder) -> list[tuple[str, dict[str, Any]]]:
    prefix = f"https://api.telegram.org/bot{_MANAGER_TOKEN}/"
    return [(str(request.url).removeprefix(prefix), json.loads(request.content)) for request in http_recorder.requests]


async def _page(**query: str) -> str:
    response = await signup_page(make_request("/signup", query=query))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    return html.unescape(bytes(response.body).decode())


def _drawn(page: str) -> str:
    """What the page shows: its body without the script."""
    return re.sub(r"<script>.*?</script>", "", page[page.index("<body") :], flags=re.S)


def _ticket(page: str) -> str:
    found = re.search(r'data-ticket="([^"]*)"', page)
    assert found is not None
    return found.group(1)


async def test_the_connect_page_opens_the_manager_bots_chat_with_its_ticket(telegram):
    page = await _page(state="flow.state", operation="connect")
    ticket = _ticket(page)
    assert await read_ticket(ticket) is not None
    drawn = _drawn(page)
    assert "<title>Connect a Telegram bot</title>" in page
    assert (
        "Open Telegram, press Start, then tap Create my bot. "
        "The bot connects to this deployment when Telegram confirms it."
    ) in drawn
    assert drawn.count("<a ") == 1
    assert f'href="https://t.me/acme_manager_bot?start={ticket}" target="_blank"' in drawn
    assert ">Open Telegram</a>" in drawn
    assert '<p id="status" role="status"></p>' in drawn
    assert 'data-callback="/oauth-bridge.html"' in drawn


async def test_the_connect_page_says_each_step_the_status_tells(telegram):
    page = await _page(state="s", operation="connect")
    script = page[page.index("<script>") :]
    for text in (
        "Waiting for Telegram…",
        "Telegram opened. Tap Create my bot in the chat.",
        "Your bot @",
        " is created. Finishing…",
        NOT_FINISHED,
    ):
        assert text in script
    assert 'fetch("signup/status/" + ticket)' in script


async def test_the_page_carries_no_secret_and_not_the_flows_state(telegram):
    page = await _page(state='"><script>flow.state', operation="connect")
    for held_back in (_MANAGER_TOKEN, "s3cret_token", "flow.state"):
        assert held_back not in page


async def test_the_page_follows_the_readers_theme_and_is_never_kept(telegram):
    response = await signup_page(make_request("/signup", query={"state": "s"}))
    assert ":root{color-scheme:light dark}" in bytes(response.body).decode()
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "connect-src 'self'" in response.headers["content-security-policy"]


async def test_the_render_readies_the_manager_bot(telegram):
    await _page(state="s", operation="connect")
    webhook = {
        "url": "https://example.test/api/channels/telegram/manager",
        "secret_token": "s3cret_token",
        "allowed_updates": ["message"],
    }
    assert _calls(telegram) == [("getMe", {}), ("setMySettings", {"can_manage_bots": True}), ("setWebhook", webhook)]

    telegram.requests.clear()
    telegram.can_manage_bots = True
    await _page(state="s", operation="connect")
    assert _calls(telegram) == [("getMe", {}), ("setWebhook", webhook)]


async def test_the_reconnect_page_goes_on_by_itself(telegram):
    page = await _page(state="s", operation="reconnect")
    ticket = await read_ticket(_ticket(page))
    assert ticket is not None
    assert ticket.bot_id is None
    drawn = _drawn(page)
    assert "Fetching the bot's token from the manager bot…" in drawn
    assert "<a " not in drawn
    assert [method for method, _ in _calls(telegram)] == ["getMe", "setMySettings", "setWebhook"]


def _assert_refused(page: str) -> None:
    assert NOT_FINISHED in _drawn(page)
    assert "<a " not in page
    assert "<script>" not in page


@pytest.mark.parametrize("operation", ["connect", "reconnect"])
async def test_a_page_with_no_state_is_refused_before_any_call(telegram, fake_redis, operation: str):
    _assert_refused(await _page(operation=operation))
    assert telegram.requests == []
    assert fake_redis.store == {}


@pytest.mark.parametrize("operation", ["connect", "reconnect"])
@pytest.mark.parametrize("status", [401, 502])
async def test_a_manager_bot_telegram_does_not_answer_for_refuses_the_page(
    http_recorder, fake_redis, operation: str, status: int
):
    http_recorder.responder = lambda request: httpx.Response(
        status, json={"ok": False, "error_code": status, "description": "Unauthorized"}
    )
    _assert_refused(await _page(state="s", operation=operation))
    assert fake_redis.store == {}


@pytest.mark.parametrize("missing", ["CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN", "TAI_PUBLIC_BASE_URL"])
async def test_a_deployment_that_runs_no_reachable_manager_bot_refuses_the_page(
    stub_app, telegram, fake_redis, monkeypatch: pytest.MonkeyPatch, missing: str
):
    if missing == "TAI_PUBLIC_BASE_URL":
        monkeypatch.setattr(stub_app.http, "public_base_url_value", None)
    else:
        monkeypatch.delenv(missing)
        reset_all_settings()
    _assert_refused(await _page(state="s"))
    assert fake_redis.store == {}


async def _status(ticket: str) -> Response:
    return await signup_status(make_request(f"/signup/status/{ticket}", path_params={"ticket": ticket}))


async def test_the_status_tells_each_step_and_then_the_end():
    ticket = await open_ticket("acme_manager_bot")
    answers = [await _status(ticket)]
    await start_in_chat(ticket, 555)
    answers.append(await _status(ticket))
    await record_created_bot(555, "222", "alice_bot")
    answers.append(await _status(ticket))
    assert [json.loads(bytes(answer.body)) for answer in answers] == [
        {"data": {"step": "opened"}},
        {"data": {"step": "started"}},
        {"data": {"step": "created", "username": "alice_bot"}},
    ]
    assert {answer.headers["cache-control"] for answer in answers} == {"no-store"}


async def test_the_status_of_a_ticket_that_is_gone_is_a_404():
    answer = await _status("gone")
    assert answer.status_code == 404
    assert json.loads(bytes(answer.body)) == {"error": "the link expired"}


async def _post(update: dict[str, Any], headers: dict[str, str] | None = None) -> Response:
    chunks = [json.dumps({"update_id": 7, **update}).encode()]
    return await manager(
        make_request("/manager", method="POST", headers=_SECRET if headers is None else headers, chunks=chunks)
    )


def _message(**content: Any) -> dict[str, Any]:
    return {"message": {"message_id": 1, "chat": {"id": 555, "type": "private"}, **content}}


async def test_the_manager_door_refuses_a_wrong_secret(telegram, fake_redis):
    ticket = await open_ticket("acme_manager_bot")
    for headers in ({}, {"X-Telegram-Bot-Api-Secret-Token": "wrong"}):
        assert (await _post(_message(text=f"/start {ticket}"), headers)).status_code == 401
    assert telegram.requests == []
    opened = await read_ticket(ticket)
    assert opened is not None
    assert opened.chat_id is None


async def test_a_start_with_a_ticket_offers_the_button(telegram):
    ticket = await open_ticket("acme_manager_bot")
    response = await _post(_message(text=f"/start {ticket}"))
    assert response.status_code == 200
    assert json.loads(bytes(response.body)) == {"data": {"status": "accepted"}}
    started = await read_ticket(ticket)
    assert started is not None
    assert started.chat_id == 555
    keyboard = [[{"text": "Create my bot", "request_managed_bot": {"request_id": 1}}]]
    assert _calls(telegram) == [
        (
            "sendMessage",
            {
                "chat_id": 555,
                "text": "Tap the button to create your bot. It connects to example.test when Telegram confirms it.",
                "reply_markup": {"keyboard": keyboard, "one_time_keyboard": True, "resize_keyboard": True},
            },
        )
    ]


async def test_a_created_bot_is_written_on_the_chats_ticket(telegram):
    ticket = await open_ticket("acme_manager_bot")
    await start_in_chat(ticket, 555)
    assert (await _post(_message(managed_bot_created=_CREATED))).status_code == 200
    created = await read_ticket(ticket)
    assert created is not None
    assert (created.bot_id, created.username) == ("222", "alice_bot")
    assert _calls(telegram) == [
        (
            "sendMessage",
            {
                "chat_id": 555,
                "text": ("Your bot @alice_bot is created. Back in your browser, the connect finishes by itself."),
                "reply_markup": {"remove_keyboard": True},
            },
        )
    ]


@pytest.mark.parametrize(
    "update",
    [
        _message(text="hello"),
        _message(text="/start"),
        _message(text="/start gone"),
        _message(photo=[]),
        _message(managed_bot_created=_CREATED),
        {"managed_bot": {"user": {"id": 555}, "bot": _CREATED["bot"]}},
    ],
    ids=["text", "bare start", "gone ticket", "no text", "chat with no ticket", "no message"],
)
async def test_any_other_update_is_ignored(telegram, fake_redis, update: dict[str, Any]):
    response = await _post(update)
    assert response.status_code == 200
    assert json.loads(bytes(response.body)) == {"data": {"status": "ignored"}}
    assert telegram.requests == []
    assert fake_redis.store == {}


async def test_a_reply_telegram_cannot_take_now_raises_for_its_repeat(http_recorder):
    ticket = await open_ticket("acme_manager_bot")
    http_recorder.responder = lambda request: httpx.Response(502, text="bad gateway")
    with pytest.raises(ChannelDeliveryError):
        await _post(_message(text=f"/start {ticket}"))


async def test_a_reply_telegram_refuses_leaves_the_step_written(http_recorder, caplog: pytest.LogCaptureFixture):
    ticket = await open_ticket("acme_manager_bot")
    http_recorder.responder = lambda request: httpx.Response(
        403, json={"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}
    )
    assert (await _post(_message(text=f"/start {ticket}"))).status_code == 200
    started = await read_ticket(ticket)
    assert started is not None
    assert started.chat_id == 555
    assert "the reply in chat 555 was refused" in caplog.text
