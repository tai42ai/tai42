"""Live integration tests against a real Slack workspace + Redis.

Run with ``pytest -m integration``. Reads ``SLACK_LIVE_TEST_BOT_TOKEN`` /
``CHANNEL_SLACK_DEFAULT_RECIPIENT`` / ``CHANNEL_SLACK_REDIS_URL`` from the
environment; a selected test fails, naming each one that is unset. Outbound only:
the reply leg is human-by-definition (proven by the offline flow tests), and nothing polls
``conversations.history``. The posted message stays visible in the channel.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import redis.asyncio as redis_asyncio
from pydantic import SecretStr
from tai42_contract.channels import ChannelDelivery, ChannelDeliveryError
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import reset_all_settings

from tai42_channel_slack.channel import SlackChannel
from tai42_channel_slack.client import auth_test
from tai42_channel_slack.correlation import thread_key

from .conftest import TEST_CONNECTION_ID, make_connection

# The live tests reach the real service, so the network block is lifted for them.
pytestmark = [pytest.mark.integration, pytest.mark.enable_socket]

_ENV_KEYS = ("SLACK_LIVE_TEST_BOT_TOKEN", "CHANNEL_SLACK_DEFAULT_RECIPIENT", "CHANNEL_SLACK_REDIS_URL")

_CORR_PREFIX = "channel:slack:corr:"


def _creds() -> dict[str, str]:
    creds = {key: os.environ.get(key, "") for key in _ENV_KEYS}
    unset = [key for key, value in creds.items() if not value]
    if unset:
        pytest.fail(
            f"{', '.join(unset)} not set: this integration test uses the Slack workspace and the Redis they name; "
            "deselect it with -m 'not integration'",
            pytrace=False,
        )
    return creds


@pytest.fixture
async def live_clients(stub_app, connectors, monkeypatch) -> AsyncIterator[redis_asyncio.Redis]:
    """Real clients, and the token's own workspace connected, through the stub facets the unit tests use."""
    creds = _creds()
    monkeypatch.setenv("CHANNEL_SLACK_DEFAULT_CONNECTION", TEST_CONNECTION_ID)
    reset_all_settings()
    http = httpx.AsyncClient()
    redis = redis_asyncio.Redis.from_url(creds["CHANNEL_SLACK_REDIS_URL"], decode_responses=True)
    stub_app.clients.by_class[HttpxClient] = http
    stub_app.clients.by_class[RedisClient] = redis
    try:
        token = creds["SLACK_LIVE_TEST_BOT_TOKEN"]
        account = await auth_test(SecretStr(token))
        connectors.connections[TEST_CONNECTION_ID] = make_connection(
            workspace_id=account["team_id"], bot_user_id=account["user_id"], token=token
        )
        yield redis
    finally:
        stub_app.clients.by_class.pop(HttpxClient, None)
        stub_app.clients.by_class.pop(RedisClient, None)
        await http.aclose()
        await redis.aclose()
        reset_all_settings()


async def test_deliver_posts_real_message(live_clients):
    redis = live_clients
    callback_url = f"http://gateway/api/interactions/callback/live-{uuid.uuid4()}"
    delivery = ChannelDelivery(
        interaction_id="live-int",
        question="[tai42-channel-slack integration test] This question expires immediately; do not reply.",
        answer_format="text",
        callback_url=callback_url,
        timeout_at=datetime.now(UTC) + timedelta(minutes=2),
        sensitive=False,
    )

    outcome = await SlackChannel().deliver(delivery)

    # The outcome names the workspace, the conversation and the posted ts, which key the correlation entry.
    [ts] = outcome.message_ids
    stored_key = f"{_CORR_PREFIX}{thread_key(outcome.our_identity, outcome.address, ts)}"
    stored = await redis.get(stored_key)
    assert stored is not None, "no correlation entry found for the delivered question"
    assert json.loads(stored)["callback_url"] == callback_url
    ttl = await redis.ttl(stored_key)
    assert ttl > 0
    await redis.delete(stored_key)


async def test_ok_false_raises_live(live_clients, monkeypatch):
    # A nonexistent channel id: Slack answers HTTP 200 with ok:false and its
    # real error code, which must surface as a loud ChannelDeliveryError.
    monkeypatch.setenv("CHANNEL_SLACK_DEFAULT_RECIPIENT", "C0DOESNOTEXIST0")
    reset_all_settings()
    delivery = ChannelDelivery(
        interaction_id="live-int",
        question="[tai42-channel-slack integration test] never delivered",
        answer_format="text",
        callback_url="http://gateway/api/interactions/callback/live-neg",
        timeout_at=datetime.now(UTC) + timedelta(minutes=2),
        sensitive=False,
    )

    with pytest.raises(ChannelDeliveryError, match="channel_not_found"):
        await SlackChannel().deliver(delivery)
