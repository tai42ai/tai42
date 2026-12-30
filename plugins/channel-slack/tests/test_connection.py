"""A workspace's connection: its steps, which one serves an act, the refusals written on it, and the probe."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import SecretStr
from tai42_contract.channels import ChannelAddressError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.steps import Account, StepRefusal
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import in_virtual_time

from tai42_channel_slack import probe
from tai42_channel_slack.client import SlackCallError
from tai42_channel_slack.connection import bot_for_send, bot_for_workspace, write_tokens_revoked
from tai42_channel_slack.connection_steps import CONNECTION_STEPS

from .conftest import (
    TEST_BOT_TOKEN,
    TEST_BOT_USER_ID,
    TEST_CONNECTION_ID,
    TEST_WORKSPACE_ID,
    make_bot,
    make_connection,
)

pytestmark = pytest.mark.usefixtures("slack_env")

_OTHER_CONNECTION = "00000000-0000-4000-8000-000000000002"
_PASTED = {"bot_token": SecretStr("xoxb-pasted")}


def _json(**body: object) -> httpx.Response:
    return httpx.Response(200, json=body)


def _record() -> ConnectionRecord:
    made_at = datetime(2026, 1, 1, tzinfo=UTC)
    return ConnectionRecord(
        owner="alice",
        connection_id=TEST_CONNECTION_ID,
        connector_id="slack_bot",
        connector_display_name="Slack bot",
        way="paste",
        kind="form",
        account_identity=TEST_WORKSPACE_ID,
        single=None,
        created_at=made_at,
        credential_written_at=made_at,
        config_values=_PASTED,
    )


# -- the steps ----------------------------------------------------------------------------


async def test_verify_answers_the_workspace_and_its_bot(http_script):
    http_script.results.append(_json(ok=True, team_id="T1", team="Acme", user_id="U1", bot_id="B1"))
    assert CONNECTION_STEPS.verify is not None

    account = await CONNECTION_STEPS.verify("paste", _PASTED)

    assert account == Account(identity="T1", details={"bot_user_id": "U1", "team_name": "Acme"})
    assert http_script.requests[0].headers["Authorization"] == "Bearer xoxb-pasted"


async def test_verify_refuses_a_token_slack_refuses_in_slacks_word(http_script):
    http_script.results.append(_json(ok=False, error="invalid_auth"))
    assert CONNECTION_STEPS.verify is not None

    with pytest.raises(StepRefusal) as refused:
        await CONNECTION_STEPS.verify("paste", _PASTED)

    assert refused.value.text == "invalid_auth"


async def test_verify_raises_where_slack_cannot_be_reached(http_script):
    http_script.results.append(httpx.ConnectError("boom"))
    assert CONNECTION_STEPS.verify is not None

    with pytest.raises(SlackCallError, match="transport failure"):
        await CONNECTION_STEPS.verify("paste", _PASTED)


async def test_revoke_revokes_the_connections_token(http_script):
    http_script.results.append(_json(ok=True, revoked=True))
    assert CONNECTION_STEPS.revoke is not None

    assert await CONNECTION_STEPS.revoke(_record()) is None

    (request,) = http_script.requests
    assert request.url.path == "/api/auth.revoke"
    assert request.headers["Authorization"] == "Bearer xoxb-pasted"


async def test_a_revocation_slack_refuses_raises(http_script):
    http_script.results.append(_json(ok=False, error="not_allowed_token_type"))
    assert CONNECTION_STEPS.revoke is not None

    with pytest.raises(SlackCallError, match="not_allowed_token_type"):
        await CONNECTION_STEPS.revoke(_record())


# -- which connection serves an act ---------------------------------------------------------


async def test_a_workspaces_bot_is_its_connections(connectors):
    assert await bot_for_workspace(TEST_WORKSPACE_ID) == make_bot()


async def test_a_bot_carries_what_its_connection_sets_for_itself(connectors):
    connectors.connections[TEST_CONNECTION_ID] = make_connection(settings={"media": {"max_image_bytes": 5}})

    bot = await bot_for_workspace(TEST_WORKSPACE_ID)

    assert bot is not None
    assert bot.settings.media == MediaIngestOwn.model_validate({"max_image_bytes": 5})


async def test_a_workspace_with_no_connection_has_no_bot(connectors, caplog):
    assert await bot_for_workspace("T0ELSE") is None
    assert "T0ELSE" in caplog.text


async def test_a_workspace_whose_connection_is_not_served_has_no_bot(connectors, caplog):
    connectors.refuse("the connection is in error")

    assert await bot_for_workspace(TEST_WORKSPACE_ID) is None
    assert "the connection is in error" in caplog.text


async def test_a_send_goes_out_as_the_workspace_it_names(connectors):
    connectors.connections[_OTHER_CONNECTION] = make_connection(_OTHER_CONNECTION, "T0OTHER", "U0OTHER", "xoxb-other")

    bot = await bot_for_send("T0OTHER")

    assert (bot.connection_id, bot.workspace_id, bot.bot_user_id) == (_OTHER_CONNECTION, "T0OTHER", "U0OTHER")
    assert bot.token.get_secret_value() == "xoxb-other"


async def test_a_send_that_names_none_goes_out_as_the_default_connection(connectors):
    assert await bot_for_send(None) == make_bot()


async def test_a_send_with_no_default_connection_names_the_setting(connectors, monkeypatch):
    monkeypatch.delenv("CHANNEL_SLACK_DEFAULT_CONNECTION")
    reset_all_settings()

    with pytest.raises(ChannelAddressError, match="CHANNEL_SLACK_DEFAULT_CONNECTION"):
        await bot_for_send(None)


@pytest.mark.parametrize(
    ("sender_identity", "named"), [(None, TEST_CONNECTION_ID), (TEST_WORKSPACE_ID, TEST_WORKSPACE_ID)]
)
async def test_a_send_whose_connection_is_gone_is_refused(connectors, sender_identity, named):
    connectors.connections.clear()

    with pytest.raises(ChannelAddressError, match=named):
        await bot_for_send(sender_identity)


@pytest.mark.parametrize("sender_identity", [None, TEST_WORKSPACE_ID])
async def test_a_send_whose_connection_is_not_served_is_refused_in_the_resolvers_words(connectors, sender_identity):
    connectors.refuse("the connection is in error")

    with pytest.raises(ChannelAddressError, match="the connection is in error"):
        await bot_for_send(sender_identity)


# -- the token's end told by an event ---------------------------------------------------------


async def test_a_revoked_bot_token_is_written_on_the_workspaces_connection(connectors):
    await write_tokens_revoked(TEST_WORKSPACE_ID, ["U0ELSE", TEST_BOT_USER_ID])

    ((connection_id, text),) = connectors.errors
    assert connection_id == TEST_CONNECTION_ID
    assert "tokens_revoked" in text


@pytest.mark.parametrize(("workspace_id", "revoked"), [(TEST_WORKSPACE_ID, ["U0ELSE"]), ("T0ELSE", [TEST_BOT_USER_ID])])
async def test_another_bots_revoked_token_writes_nothing(connectors, workspace_id, revoked):
    await write_tokens_revoked(workspace_id, revoked)

    assert connectors.errors == []


async def test_a_connection_revoked_meanwhile_takes_no_write(connectors, caplog):
    connectors.write_failure = ConnectionConflictError("connection is revoked")

    with caplog.at_level(logging.INFO, logger="tai42_channel_slack.connection"):
        await write_tokens_revoked(TEST_WORKSPACE_ID, [TEST_BOT_USER_ID])

    assert "is revoked" in caplog.text


# -- the probe -----------------------------------------------------------------------------------


async def test_the_probe_reads_a_standing_token(http_script):
    http_script.results.append(_json(ok=True, team_id="T1"))

    assert await probe.read_credential(make_connection()) is None

    assert http_script.requests[0].url.path == "/api/auth.test"
    assert http_script.requests[0].headers["Authorization"] == f"Bearer {TEST_BOT_TOKEN}"


@pytest.mark.parametrize("error", ["invalid_auth", "token_revoked", "account_inactive", "token_expired"])
async def test_the_probe_reads_a_refused_token_in_slacks_word(http_script, error):
    http_script.results.append(_json(ok=False, error=error))

    assert await probe.read_credential(make_connection()) == error


@pytest.mark.parametrize(
    "result", [_json(ok=False, error="internal_error"), httpx.Response(503), httpx.ConnectError("boom")]
)
async def test_the_probe_raises_on_any_other_answer(http_script, result):
    http_script.results.append(result)

    with pytest.raises(SlackCallError):
        await probe.read_credential(make_connection())


def test_each_interval_one_process_probes_and_a_refusal_is_written(
    stub_app, connectors, channels, fake_redis, monkeypatch
):
    channels.probe_interval = 10
    stub_app.lifecycle.periodic_loops.clear()

    async def refused(token: SecretStr) -> dict[str, object]:
        return {"ok": False, "error": "token_revoked"}

    monkeypatch.setattr(probe, "auth_test", refused)

    @in_virtual_time
    async def scenario() -> None:
        await probe.start_probe()
        await asyncio.sleep(3)
        await probe.start_probe()
        await asyncio.sleep(11)
        for cancel in stub_app.lifecycle.periodic_loops:
            await cancel()

    scenario()

    assert connectors.errors == [(TEST_CONNECTION_ID, "token_revoked")]
    assert "channel:slack_bot:probe" in fake_redis.store
