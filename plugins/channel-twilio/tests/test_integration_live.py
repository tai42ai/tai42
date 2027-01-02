"""Live integration tests against the real Twilio Messages API (outbound only).

Run with ``pytest -m integration``. Reads the Twilio account, its number and
the recipient from the environment (``_ENV_KEYS``); a selected test fails, naming each one that is
unset. Only the outbound send is live; the correlation store stays the in-memory fake, so
``deliver()`` proves the real Twilio accept while writing no external state.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import reset_all_settings

from tai42_channel_twilio.channel_door import status_callback_url
from tai42_channel_twilio.client import send_message
from tai42_channel_twilio.connection import TwilioAccount, sending_account
from tai42_channel_twilio.settings import twilio_settings

from .conftest import DEFAULT_CONNECTION_ID, MOUNT_BASE, PUBLIC_BASE_URL, FakeRedis, make_channel, make_delivery

_ENV_KEYS = (
    "CHANNEL_TWILIO_ACCOUNT_SID",
    "CHANNEL_TWILIO_AUTH_TOKEN",
    "CHANNEL_TWILIO_FROM",
    "CHANNEL_TWILIO_DEFAULT_RECIPIENT",
)


# The live tests reach the real service, so the network block is lifted for them.
pytestmark = [pytest.mark.integration, pytest.mark.enable_socket]


def _require_creds() -> None:
    """Fail the calling test, naming each credential variable that is unset."""
    unset = [key for key in _ENV_KEYS if not os.environ.get(key)]
    if unset:
        pytest.fail(
            f"{', '.join(unset)} not set: this integration test sends through the Twilio account they name; "
            "deselect it with -m 'not integration'",
            pytrace=False,
        )


class _LiveHttpx:
    """One-shot real ``httpx.AsyncClient`` per call — the live stand-in for the pooled client."""

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        async with httpx.AsyncClient(trust_env=False, timeout=30.0) as client:
            return await client.post(url, **kwargs)


@pytest.fixture(autouse=True)
def live_clients(stub_app, monkeypatch: pytest.MonkeyPatch):
    _require_creds()
    stub_app.connectors.connect(
        DEFAULT_CONNECTION_ID,
        os.environ["CHANNEL_TWILIO_FROM"],
        account_sid=os.environ["CHANNEL_TWILIO_ACCOUNT_SID"],
        auth_token=os.environ["CHANNEL_TWILIO_AUTH_TOKEN"],
    )
    monkeypatch.setenv("CHANNEL_TWILIO_DEFAULT_CONNECTION", DEFAULT_CONNECTION_ID)
    # The operator's real env must win over any cached test settings, and the
    # send path must reach the real API (the correlation store stays in-memory).
    reset_all_settings()
    stub_app.clients.by_class[HttpxClient] = _LiveHttpx()
    stub_app.clients.by_class[RedisClient] = FakeRedis()
    yield
    reset_all_settings()


def _status_callback(account: TwilioAccount) -> str:
    return status_callback_url(f"{PUBLIC_BASE_URL}{MOUNT_BASE}", account.number)


async def test_send_message_returns_a_message_sid():
    settings = twilio_settings()
    assert settings.default_recipient is not None
    account = await sending_account(None)

    sid = await send_message(
        account,
        to=settings.default_recipient,
        status_callback=_status_callback(account),
        body="tai42-channel-twilio live smoke: send_message",
    )

    assert sid.startswith(("SM", "MM"))


async def test_send_to_magic_invalid_number_raises_loudly():
    from tai42_contract.channels import ChannelDeliveryError

    account = await sending_account(None)

    # +15005550001 is Twilio's magic invalid number under test credentials; under
    # live credentials it is an invalid 'To' — either way the send is rejected
    # with a Twilio error code and surfaces as the loud failure path.
    with pytest.raises(ChannelDeliveryError, match="code="):
        await send_message(
            account,
            to="+15005550001",
            status_callback=_status_callback(account),
            body="tai42-channel-twilio live smoke: invalid recipient",
        )


async def test_full_deliver_reaches_the_configured_human(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TWILIO_REDIS_URL", "redis://in-memory-fake/0")
    reset_all_settings()

    await make_channel().deliver(
        make_delivery(question="tai42-channel-twilio live smoke: full deliver — reply is not expected.")
    )
