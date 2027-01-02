"""The number a call goes out from: the reads of its connection, and a refused token written on it."""

from __future__ import annotations

import logging

import httpx
import pytest
from pydantic import SecretStr
from tai42_contract.channels import ChannelAddressError, ChannelDeliveryError
from tai42_contract.connectors.models import ConnectionRefusal
from tai42_kit.clients.testing import queued_response
from tai42_kit.settings import reset_all_settings

from tai42_channel_whatsapp.connection import (
    SendingNumber,
    WhatsAppConnectionOwn,
    connection_settings,
    graph_call,
    number_by_account,
    sending_identity,
    sending_number,
)
from tai42_channel_whatsapp.graph import GraphRefusedError
from tai42_channel_whatsapp.settings import whatsapp_settings

from .conftest import CONNECTION_ID, PHONE_NUMBER_ID, FakeHttpx, _StubApp, make_connection

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_OTHER_ID = "00000000-0000-4000-8000-000000000002"
_OTHER_NUMBER = "20000000000002"
_REFUSED = "The connection of +1 555-111-2222 is revoked. Reconnect it."
_URL = "https://graph.example/v1/thing"


def _refusal(status: int, code: int) -> httpx.Response:
    return queued_response(status, json={"error": {"code": code, "message": "Meta says no"}})


async def test_a_number_is_read_from_its_accounts_connection(stub_app: _StubApp):
    stub_app.connectors.hold(make_connection(_OTHER_ID, _OTHER_NUMBER, waba_id="WABA-2", access_token="other-token"))
    expected = SendingNumber(_OTHER_ID, _OTHER_NUMBER, "WABA-2", SecretStr("other-token"))

    assert await number_by_account(_OTHER_NUMBER) == expected
    assert await sending_number(_OTHER_NUMBER) == expected


async def test_a_number_carries_the_settings_its_connection_holds(stub_app: _StubApp):
    held = {"template_contact_window_days": 7, "media": {"image_mime_allowlist": ["image/png"]}}
    stub_app.connectors.hold(make_connection(settings=held))

    number = await sending_number(PHONE_NUMBER_ID)

    assert number.settings == WhatsAppConnectionOwn.model_validate(held)
    assert number.settings.media.model_dump(exclude_none=True) == {"image_mime_allowlist": frozenset({"image/png"})}


@pytest.mark.parametrize("own", [7, 0])
async def test_a_numbers_own_window_stands_over_the_installations(stub_app: _StubApp, own: int):
    media = {"max_image_bytes": 10}
    stub_app.connectors.hold(make_connection(settings={"template_contact_window_days": own, "media": media}))

    settings = connection_settings(await sending_number(PHONE_NUMBER_ID))

    assert settings == whatsapp_settings().model_copy(update={"template_contact_window_days": own})


async def test_a_number_that_sets_nothing_uses_the_installations_settings(stub_app: _StubApp):
    assert connection_settings(await sending_number(PHONE_NUMBER_ID)) == whatsapp_settings()


async def test_with_no_sender_the_default_connection_is_read_by_its_id(stub_app: _StubApp, number: SendingNumber):
    assert await sending_number(None) == number
    assert stub_app.connectors.reads == [("id", CONNECTION_ID)]


async def test_every_read_asks_the_platform_once_and_keeps_nothing(stub_app: _StubApp):
    first = await sending_number(PHONE_NUMBER_ID)
    stub_app.connectors.hold(make_connection(access_token="renewed"))
    second = await sending_number(PHONE_NUMBER_ID)

    assert first.access_token.get_secret_value() != second.access_token.get_secret_value() == "renewed"
    assert stub_app.connectors.reads == [("account", PHONE_NUMBER_ID)] * 2


async def test_the_door_is_answered_a_refused_connections_refusal(stub_app: _StubApp):
    stub_app.connectors.refuse(CONNECTION_ID, _REFUSED)

    assert await number_by_account(PHONE_NUMBER_ID) == ConnectionRefusal(_REFUSED)


async def test_the_door_is_answered_none_for_a_number_with_no_connection(stub_app: _StubApp):
    assert await number_by_account(_OTHER_NUMBER) is None


@pytest.mark.parametrize("sender", [None, PHONE_NUMBER_ID])
async def test_a_send_from_a_refused_connection_carries_the_resolvers_text(stub_app: _StubApp, sender: str | None):
    stub_app.connectors.refuse(CONNECTION_ID, _REFUSED)

    with pytest.raises(ChannelAddressError) as refused:
        await sending_number(sender)
    assert (str(refused.value), refused.value.retryable) == (_REFUSED, False)


async def test_a_send_from_a_number_with_no_connection_is_refused(stub_app: _StubApp):
    with pytest.raises(ChannelAddressError, match=f"number {_OTHER_NUMBER} has no connection"):
        await sending_number(_OTHER_NUMBER)


@pytest.mark.parametrize("read", [sending_number, sending_identity])
async def test_a_default_connection_that_does_not_stand_is_refused_by_name(stub_app: _StubApp, read):
    stub_app.connectors.drop(CONNECTION_ID)

    with pytest.raises(ChannelAddressError, match=f"CHANNEL_WHATSAPP_DEFAULT_CONNECTION names {CONNECTION_ID}"):
        await read(None)


@pytest.mark.parametrize("read", [sending_number, sending_identity])
async def test_an_unset_default_connection_is_the_settings_refusal(
    stub_app: _StubApp, monkeypatch: pytest.MonkeyPatch, read
):
    monkeypatch.delenv("CHANNEL_WHATSAPP_DEFAULT_CONNECTION")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_WHATSAPP_DEFAULT_CONNECTION"):
        await read(None)
    assert stub_app.connectors.reads == []


async def test_the_default_identity_is_read_without_serving_the_connection(stub_app: _StubApp):
    stub_app.connectors.refuse(CONNECTION_ID, _REFUSED)

    assert await sending_identity(None) == PHONE_NUMBER_ID
    assert stub_app.connectors.reads == [("list", "whatsapp")]


async def test_a_given_identity_is_answered_without_a_read(stub_app: _StubApp):
    assert await sending_identity(_OTHER_NUMBER) == _OTHER_NUMBER
    assert stub_app.connectors.reads == []


async def test_a_call_carries_the_numbers_token(fake_httpx: FakeHttpx, number: SendingNumber):
    fake_httpx.responses.append(queued_response(200, json={}))

    await graph_call(number, _URL, {"a": 1}, asked="the thing")

    (call,) = fake_httpx.calls
    assert (call["url"], call["json"]) == (_URL, {"a": 1})
    assert call["headers"] == {"Authorization": "Bearer test-access-token"}


@pytest.mark.parametrize("code", [0, 190])
async def test_a_refused_token_is_written_on_its_connection(
    stub_app: _StubApp, fake_httpx: FakeHttpx, number: SendingNumber, code: int
):
    fake_httpx.responses.append(_refusal(401, code))

    with pytest.raises(GraphRefusedError, match=f"HTTP 401: code={code}"):
        await graph_call(number, _URL, {}, asked="the thing")
    assert stub_app.connectors.error_writes == [(CONNECTION_ID, "Meta says no")]


@pytest.mark.parametrize(
    "answer",
    [
        _refusal(400, 131030),
        _refusal(429, 80007),
        _refusal(500, 1),
        httpx.Response(503, text="down", request=httpx.Request("POST", _URL)),
        httpx.ConnectError("no route"),
    ],
)
async def test_any_other_failure_writes_nothing(
    stub_app: _StubApp, fake_httpx: FakeHttpx, number: SendingNumber, answer: httpx.Response | Exception
):
    fake_httpx.responses.append(answer)

    with pytest.raises(ChannelDeliveryError):
        await graph_call(number, _URL, {}, asked="the thing")
    assert stub_app.connectors.error_writes == []


@pytest.mark.parametrize("meanwhile", ["revoked", "removed"])
async def test_the_answer_stays_the_refusal_where_the_connection_takes_no_write(
    stub_app: _StubApp,
    fake_httpx: FakeHttpx,
    number: SendingNumber,
    caplog: pytest.LogCaptureFixture,
    meanwhile: str,
):
    if meanwhile == "revoked":
        stub_app.connectors.hold(make_connection(state="revoked"))
    else:
        stub_app.connectors.drop(CONNECTION_ID)
    fake_httpx.responses.append(_refusal(401, 190))

    with caplog.at_level(logging.WARNING), pytest.raises(GraphRefusedError, match="code=190"):
        await graph_call(number, _URL, {}, asked="the thing")
    assert stub_app.connectors.error_writes == []
    assert f"credential of connection {CONNECTION_ID} could not be written" in caplog.text
