"""The Twilio REST calls: what a send posts, what the account read answers, and what each writes on the connection."""

from __future__ import annotations

import httpx
import pytest
from pydantic import SecretStr
from tai42_contract.channels import ChannelDeliveryError

from tai42_channel_twilio.client import read_account, send_message
from tai42_channel_twilio.connection import TwilioAccount

pytestmark = pytest.mark.usefixtures("no_twilio_env")

ACCOUNT = TwilioAccount(
    connection_id="00000000-0000-4000-8000-000000000002",
    number="+15550000009",
    account_sid="AC2",
    auth_token=SecretStr("second-token"),
)
STATUS_CALLBACK = "https://public.example/api/channels/twilio/status/%2B15550000009"
CREDENTIAL_REFUSED = {"code": 20003, "message": "Authenticate", "status": 401}

# Every failure that says nothing of the credential.
OTHER_FAILURES = [
    pytest.param(httpx.Response(429, json={"code": 20429, "message": "Too Many Requests"}), id="rate-limit"),
    pytest.param(httpx.Response(503, text="<html>unavailable</html>"), id="server-error"),
    pytest.param(httpx.Response(502, json=["bad gateway"]), id="not-an-error-object"),
    pytest.param(httpx.Response(400, json={"code": 21211, "message": "Invalid 'To'"}), id="recipient"),
    pytest.param(httpx.ConnectError("no route"), id="transport"),
]


async def _send(**overrides) -> str:
    return await send_message(
        ACCOUNT, **{"to": "+15550000002", "body": "Hi", "status_callback": STATUS_CALLBACK, **overrides}
    )


async def test_a_send_posts_the_accounts_pair_number_and_status_callback(fake_httpx):
    fake_httpx.responses.append(httpx.Response(201, json={"sid": "SM1"}))

    assert await _send() == "SM1"

    assert fake_httpx.calls == [
        {
            "url": "https://api.twilio.com/2010-04-01/Accounts/AC2/Messages.json",
            "data": {"To": "+15550000002", "From": "+15550000009", "StatusCallback": STATUS_CALLBACK, "Body": "Hi"},
            "json": None,
            "auth": ("AC2", "second-token"),
        }
    ]


async def test_a_media_only_send_names_its_media_and_no_body(fake_httpx):
    fake_httpx.responses.append(httpx.Response(201, json={"sid": "SM1"}))

    await _send(body="", media_urls=("https://cdn.example/a.png", "https://cdn.example/b.png"))

    form = fake_httpx.calls[0]["data"]
    assert form["MediaUrl"] == ["https://cdn.example/a.png", "https://cdn.example/b.png"]
    assert "Body" not in form


async def test_a_send_answered_without_a_sid_raises(fake_httpx):
    fake_httpx.responses.append(httpx.Response(201, json={}))
    with pytest.raises(ChannelDeliveryError, match="no MessageSid"):
        await _send()


async def test_a_refused_credential_at_a_send_is_written_with_the_vendors_text(fake_httpx, connectors):
    fake_httpx.responses.append(httpx.Response(401, json=CREDENTIAL_REFUSED))

    with pytest.raises(ChannelDeliveryError, match="HTTP 401: code=20003 message='Authenticate'"):
        await _send()

    assert connectors.errors == [(ACCOUNT.connection_id, "code=20003 message='Authenticate' status=401")]


async def test_a_failing_write_leaves_the_sends_refusal_the_answer(fake_httpx, connectors, caplog):
    fake_httpx.responses.append(httpx.Response(401, json=CREDENTIAL_REFUSED))
    connectors.write_failure = RuntimeError("the connection is revoked")

    with pytest.raises(ChannelDeliveryError, match="code=20003"):
        await _send()

    assert f"connection {ACCOUNT.connection_id} could not be written" in caplog.text
    assert "the connection is revoked" in caplog.text


@pytest.mark.parametrize("failure", OTHER_FAILURES)
async def test_any_other_failed_send_raises_and_writes_nothing(fake_httpx, connectors, failure):
    fake_httpx.responses.append(failure)
    with pytest.raises(ChannelDeliveryError):
        await _send()
    assert connectors.errors == []
    assert len(fake_httpx.calls) == 1


async def test_the_account_read_answers_nothing_where_the_credential_stands(fake_httpx):
    fake_httpx.responses.append(httpx.Response(200, json={"sid": "AC2", "status": "active"}))

    assert await read_account(ACCOUNT) is None

    assert fake_httpx.calls == [
        {"url": "https://api.twilio.com/2010-04-01/Accounts/AC2.json", "auth": ("AC2", "second-token")}
    ]


async def test_the_account_read_answers_the_vendors_text_where_the_credential_is_refused(fake_httpx, connectors):
    fake_httpx.responses.append(httpx.Response(401, json=CREDENTIAL_REFUSED))

    assert await read_account(ACCOUNT) == "code=20003 message='Authenticate' status=401"

    assert connectors.errors == []


@pytest.mark.parametrize("failure", OTHER_FAILURES)
async def test_the_account_read_raises_on_any_other_failure(fake_httpx, failure):
    fake_httpx.responses.append(failure)
    with pytest.raises(ChannelDeliveryError):
        await read_account(ACCOUNT)
