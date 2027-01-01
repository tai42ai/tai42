"""The steps of a bot's connection: the token checked, the created bot's token fetched, the webhook set and removed."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from tai42_contract.channels import ChannelDeliveryError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.steps import Account, StepRefusal
from tai42_kit.settings import NotConfiguredError, reset_all_settings

from tai42_channel_telegram.connection_steps import after_connect, check_connection_settings, exchange, revoke, verify
from tai42_channel_telegram.connections import CONNECTOR_ID, TelegramConnectionOwn
from tai42_channel_telegram.signup_page import NOT_FINISHED
from tai42_channel_telegram.signup_store import open_ticket, record_created_bot, start_in_chat

from .conftest import _TOKEN, BOT_ID, StubConnectors

_MANAGER_TOKEN = "999:manager-token"
_FIELDS = {"bot_token": SecretStr(_TOKEN)}


@pytest.fixture(autouse=True)
def manager_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN", _MANAGER_TOKEN)
    reset_all_settings()


@pytest.fixture
async def connection(connectors: StubConnectors) -> ConnectionRecord:
    (facts,) = await connectors.list_connections(CONNECTOR_ID)
    return ConnectionRecord(**facts.model_dump(), config_values=_FIELDS)


def _answers(http_recorder, result: Any) -> None:
    http_recorder.responder = lambda request: httpx.Response(200, json={"ok": True, "result": result})


def _refuses(http_recorder, description: str) -> None:
    http_recorder.responder = lambda request: httpx.Response(
        400, json={"ok": False, "error_code": 400, "description": description}
    )


def _calls(http_recorder) -> list[tuple[str, dict[str, Any]]]:
    return [(str(request.url), json.loads(request.content)) for request in http_recorder.requests]


async def _created_ticket() -> str:
    ticket = await open_ticket("acme_manager_bot")
    await start_in_chat(ticket, 555)
    await record_created_bot(555, "222", "alice_bot")
    return ticket


async def test_verify_answers_the_bot_the_token_is_of(http_recorder):
    _answers(http_recorder, {"id": 123456, "is_bot": True, "first_name": "Acme", "username": "acme_bot"})
    assert await verify("paste", _FIELDS) == Account(identity=BOT_ID, details={"username": "acme_bot"})
    assert _calls(http_recorder) == [(f"https://api.telegram.org/bot{_TOKEN}/getMe", {})]


async def test_verify_refuses_a_token_in_telegrams_words(http_recorder):
    _refuses(http_recorder, "Unauthorized")
    with pytest.raises(StepRefusal) as excinfo:
        await verify("paste", _FIELDS)
    assert excinfo.value.text == "Unauthorized"


async def test_exchange_at_a_connect_takes_the_bot_created_in_the_chat(http_recorder, fake_redis):
    ticket = await _created_ticket()
    _answers(http_recorder, "222:managed-token")
    credential = await exchange(ticket, {}, {}, None)
    assert credential.fields == {"bot_token": SecretStr("222:managed-token")}
    assert credential.account == Account(identity="222", details={"username": "alice_bot"})
    assert credential.access_token is None
    assert credential.expires_at is None
    assert _calls(http_recorder) == [
        (f"https://api.telegram.org/bot{_MANAGER_TOKEN}/getManagedBotToken", {"user_id": 222})
    ]


async def test_exchange_at_a_reconnect_takes_the_records_bot_whatever_the_ticket_holds(http_recorder, fake_redis):
    record = Account(identity=BOT_ID, details={"username": "acme_bot"})
    _answers(http_recorder, "123456:renewed-token")
    for ticket in (await _created_ticket(), await open_ticket("acme_manager_bot")):
        credential = await exchange(ticket, {}, {}, record)
        assert credential.fields == {"bot_token": SecretStr("123456:renewed-token")}
        assert credential.account == record
    assert [payload for _, payload in _calls(http_recorder)] == [{"user_id": 123456}] * 2


@pytest.mark.parametrize("account", [None, Account(identity=BOT_ID)], ids=["connect", "reconnect"])
async def test_exchange_refuses_a_ticket_that_is_gone(http_recorder, fake_redis, account: Account | None):
    with pytest.raises(StepRefusal) as excinfo:
        await exchange("gone", {}, {}, account)
    assert excinfo.value.text == NOT_FINISHED
    assert http_recorder.requests == []


async def test_exchange_refuses_a_connect_whose_chat_created_no_bot(http_recorder, fake_redis):
    ticket = await open_ticket("acme_manager_bot")
    await start_in_chat(ticket, 555)
    with pytest.raises(StepRefusal) as excinfo:
        await exchange(ticket, {}, {}, None)
    assert excinfo.value.text == NOT_FINISHED
    assert http_recorder.requests == []


async def test_exchange_refuses_a_bot_the_manager_bot_does_not_hold_in_telegrams_words(http_recorder, fake_redis):
    _refuses(http_recorder, "Bad Request: the bot is not managed")
    with pytest.raises(StepRefusal) as excinfo:
        await exchange(await _created_ticket(), {}, {}, None)
    assert excinfo.value.text == "Bad Request: the bot is not managed"


async def test_after_connect_points_the_bot_at_its_own_door(http_recorder, connection: ConnectionRecord):
    assert await after_connect(connection) is None
    assert _calls(http_recorder) == [
        (
            f"https://api.telegram.org/bot{_TOKEN}/setWebhook",
            {
                "url": f"https://example.test/api/channels/telegram/inbound/{BOT_ID}",
                "secret_token": "s3cret_token",
                "allowed_updates": ["message", "callback_query", "message_reaction"],
            },
        )
    ]


async def test_after_connect_refuses_in_telegrams_words(http_recorder, connection: ConnectionRecord):
    _refuses(http_recorder, "Bad Request: bad webhook: HTTPS url must be provided for webhook")
    with pytest.raises(StepRefusal) as excinfo:
        await after_connect(connection)
    assert excinfo.value.text == "Bad Request: bad webhook: HTTPS url must be provided for webhook"


async def test_after_connect_needs_the_public_address(stub_app, http_recorder, connection, monkeypatch):
    monkeypatch.setattr(stub_app.http, "public_base_url_value", None)
    with pytest.raises(NotConfiguredError, match="TAI_PUBLIC_BASE_URL"):
        await after_connect(connection)
    assert http_recorder.requests == []


async def test_revoke_removes_the_webhook_and_leaves_the_token(http_recorder, connection: ConnectionRecord):
    assert await revoke(connection) == "skipped"
    assert _calls(http_recorder) == [(f"https://api.telegram.org/bot{_TOKEN}/deleteWebhook", {})]


async def test_a_refused_revoke_raises(http_recorder, connection: ConnectionRecord):
    _refuses(http_recorder, "Unauthorized")
    with pytest.raises(ChannelDeliveryError, match="deleteWebhook"):
        await revoke(connection)


@pytest.mark.parametrize("step", ["verify", "exchange", "after_connect", "revoke"])
async def test_a_transient_answer_is_every_steps_raise(http_recorder, fake_redis, connection, step: str):
    ticket = await _created_ticket()
    http_recorder.responder = lambda request: httpx.Response(502, text="bad gateway")
    acts = {
        "verify": lambda: verify("paste", _FIELDS),
        "exchange": lambda: exchange(ticket, {}, {}, None),
        "after_connect": lambda: after_connect(connection),
        "revoke": lambda: revoke(connection),
    }
    with pytest.raises(ChannelDeliveryError) as excinfo:
        await acts[step]()
    assert excinfo.value.retryable is True
    assert _TOKEN not in str(excinfo.value)
    assert _MANAGER_TOKEN not in str(excinfo.value)


@pytest.mark.parametrize(
    "settings",
    [{"api_base_url": "https://example.test"}, {"option_tap_ttl_seconds": 0}, {"media": {"max_image_bytes": 0}}],
    ids=["not a bot's to set", "no tap time", "no image size"],
)
def test_a_bots_own_settings_refuse_what_the_shape_does_not_take(settings: dict[str, Any]):
    with pytest.raises(ValidationError):
        TelegramConnectionOwn.model_validate(settings)


def test_a_bots_own_media_is_held_to_the_media_settings_rules():
    check_connection_settings(TelegramConnectionOwn())
    check_connection_settings(TelegramConnectionOwn.model_validate({"media": {"max_image_bytes": 10}}))
    check_connection_settings(
        TelegramConnectionOwn.model_validate({"media": {"document_mime_allowlist": ["application/pdf"]}})
    )
    own = TelegramConnectionOwn.model_validate({"media": {"document_none_sniff_mime_allowlist": ["text/markdown"]}})
    with pytest.raises(ValueError, match="must be on the document allowlist"):
        check_connection_settings(own)
