"""Live integration tests against the real Telegram Bot API.

Run with ``pytest -m integration``. Reads the token of the bot to send as from
``TELEGRAM_LIVE_BOT_TOKEN``, connected here as the default connection, and
``CHANNEL_TELEGRAM_DEFAULT_RECIPIENT`` from the environment; a selected test fails,
naming each one that is unset. Never calls ``setWebhook`` — it must not repoint a live bot's
production webhook.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from tai42_contract.channels import ChannelDelivery
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.settings import reset_all_settings

from tai42_channel_telegram import TelegramChannel, telegram_settings

from .conftest import CONNECTION_ID, StubConnectors

# The live tests reach the real service, so the network block is lifted for them.
pytestmark = [pytest.mark.integration, pytest.mark.enable_socket]

_ENV_KEYS = ("TELEGRAM_LIVE_BOT_TOKEN", "CHANNEL_TELEGRAM_DEFAULT_RECIPIENT")


@pytest.fixture(autouse=True)
def live_token(connectors: StubConnectors, monkeypatch: pytest.MonkeyPatch) -> str:
    """The live bot's token, its bot connected as the default connection."""
    unset = [key for key in _ENV_KEYS if not os.environ.get(key)]
    if unset:
        pytest.fail(
            f"{', '.join(unset)} not set: this integration test sends through the Telegram bot they name; "
            "deselect it with -m 'not integration'",
            pytrace=False,
        )
    token = os.environ["TELEGRAM_LIVE_BOT_TOKEN"]
    connectors.reset()
    connectors.connect(token.partition(":")[0], token, CONNECTION_ID)
    monkeypatch.setenv("CHANNEL_TELEGRAM_DEFAULT_CONNECTION", CONNECTION_ID)
    reset_all_settings()
    return token


@pytest.fixture
async def real_http(stub_app):
    """A real-transport httpx client bound where the plugin expects its pool."""
    client = httpx.AsyncClient(trust_env=False)
    stub_app.clients.by_class[HttpxClient] = client
    try:
        yield client
    finally:
        stub_app.clients.by_class.pop(HttpxClient, None)
        await client.aclose()


async def test_get_me_authenticates(real_http, live_token):
    settings = telegram_settings()
    response = await real_http.get(f"{settings.api_base_url}/bot{live_token}/getMe")
    assert response.status_code == 200
    assert response.json()["ok"] is True


async def test_deliver_sends_real_force_reply(real_http, fake_redis):
    delivery = ChannelDelivery(
        interaction_id="smoke-text",
        question="[tai42-channel-telegram smoke] reply not required",
        answer_format="text",
        callback_url="https://example.org/smoke",
        timeout_at=datetime.now(UTC) + timedelta(seconds=120),
        sensitive=False,
    )
    await TelegramChannel().deliver(delivery)
    # The question's correlation, and its anchor under the question's id.
    assert len(fake_redis.store) == 2
    assert all(ttl > 0 for ttl in fake_redis.ttls.values())


async def test_deliver_external_sends_url_button(real_http, fake_redis):
    delivery = ChannelDelivery(
        interaction_id="smoke-external",
        question="[tai42-channel-telegram smoke] tap not required",
        answer_format="external",
        callback_url="https://example.org/smoke",
        timeout_at=datetime.now(UTC) + timedelta(seconds=120),
        sensitive=False,
    )
    await TelegramChannel().deliver(delivery)
    assert fake_redis.store == {}
