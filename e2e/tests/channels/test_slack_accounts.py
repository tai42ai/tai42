"""A Slack workspace as an account of the channel: connected by its pasted bot token, and served by it alone.

* the pasted token stands for the workspace and the bot Slack names for it, and is shown nowhere again; a
  token Slack refuses is refused in Slack's own word;
* a send goes out with the token of the connection it is sent from, a form is opened and painted with it too, and
  a send with no workspace to go out from is refused;
* a reply or a tap counts only in the workspace and the conversation its question was posted in, the workspace the
  one Slack delivers the event to;
* a token Slack takes back is written on its connection, whoever finds it first: a send, the probe, or
  Slack's own ``tokens_revoked`` event;
* a disconnect revokes the token at Slack, and the workspace's messages reach nobody afterwards.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tai42_e2e.channel_doors import SLACK_INBOUND_PATH, SLACK_INTERACTIVE_PATH, post_inbound
from tai42_e2e.channel_stubs import SLACK_BOT_USER, SLACK_PARTICIPANT_USER, SLACK_TEAM, FakeSlack, VendorAnswer
from tai42_e2e.connections import (
    account_connection,
    assert_connect_fails,
    connect_channel_account,
    connected_accounts,
    connection_view,
    connections_of,
    connector_directory,
    name_default_connection,
    refused_connect,
    told_out_of_use,
)
from tai42_e2e.manifests import SLACK_ALLOWED_RECIPIENTS, SLACK_DEFAULT_RECIPIENT, channel_account_fields
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.stack import TaiStack

from ._slack_support import SLACK_NEEDS, SlackModal, asked, interact, open_button, signing_secret, tap
from ._support import tool_content_text

pytestmark = [pytest.mark.backendless, pytest.mark.leg("mock", "slack"), pytest.mark.needs(*SLACK_NEEDS)]

_TOKENS_REVOKED = "Slack sent tokens_revoked: the bot's token was revoked in the workspace"


@dataclass(frozen=True)
class _Workspace:
    """A workspace installed at the fake Slack: its id, its bot's user id, the bot's token."""

    team: str
    bot_user: str
    token: str


def _install(slack: FakeSlack) -> _Workspace:
    mark = uuid.uuid4().hex[:10].upper()
    team = f"T0{mark}"
    workspace = _Workspace(team, f"U0{mark}", channel_account_fields("slack", team)["bot_token"])
    slack.workspaces[workspace.token] = {"team_id": team, "team": f"Acme {mark}", "user_id": workspace.bot_user}
    return workspace


async def _disconnect(stack: TaiStack, connection_id: str) -> dict[str, Any]:
    return await stack.api(port=stack.port_a).delete(f"/api/connections/{connection_id}")


@asynccontextmanager
async def _connected(stack: TaiStack, workspace: _Workspace) -> AsyncIterator[str]:
    """``workspace`` connected while the block runs; its connection's id."""
    connection_id = str((await connect_channel_account(stack.api(), "slack", workspace.team))["connection_id"])
    try:
        yield connection_id
    finally:
        await _disconnect(stack, connection_id)


@asynccontextmanager
async def _sending(stack: TaiStack, workspace: _Workspace) -> AsyncIterator[str]:
    """``workspace`` connected, and every send with no sender going out from it, while the block runs."""
    api = stack.api(port=stack.port_a)
    before = await account_connection(api, "slack", SLACK_TEAM)
    async with _connected(stack, workspace) as connection_id:
        await name_default_connection(api, "slack", connection_id)
        try:
            yield connection_id
        finally:
            await name_default_connection(api, "slack", before)


async def _message(stack: TaiStack, slack: FakeSlack, *, event_id: str | None = None, **event: Any) -> httpx.Response:
    """Deliver one message event as Slack does."""
    inbound = slack.build_inbound(
        signing_secret=signing_secret(stack), event_id=event_id or f"Ev{uuid.uuid4().hex}", **event
    )
    return await post_inbound(stack, SLACK_INBOUND_PATH, inbound)


async def _tokens_revoked(stack: TaiStack, slack: FakeSlack, workspace: _Workspace, bot_user: str) -> None:
    """Have Slack tell that the token of ``bot_user`` was revoked in ``workspace``."""
    event = slack.build_tokens_revoked(
        signing_secret=signing_secret(stack), team_id=workspace.team, bot_user_id=bot_user
    )
    answer = await post_inbound(stack, SLACK_INBOUND_PATH, event)
    assert (answer.status_code, answer.json()) == (200, {"status": "accepted"})


async def test_the_connector_is_listed_with_its_nouns_labels_and_one_way(channel_stack: TaiStack) -> None:
    listed = (await connector_directory(channel_stack.api()))["slack_bot"]
    assert (listed["display_name"], listed["cardinality"], listed["noun"]) == (
        "Slack bot",
        "many",
        {"one": "bot", "many": "bots"},
    )
    assert listed["details_labels"] == [
        {"key": "bot_user_id", "label": "Bot user id"},
        {"key": "team_name", "label": "Workspace"},
    ]
    (way,) = listed["ways"]
    assert (way["id"], way["label"], way["kind"]) == ("paste", "Enter the values yourself", "form")
    (field,) = way["fields"]
    assert (field["key"], field["label"], field["required"], field["secret"]) == ("bot_token", "Bot token", True, True)


async def test_a_pasted_token_stands_for_its_workspace_and_is_shown_nowhere(
    channel_stack: TaiStack, fake_slack: FakeSlack
) -> None:
    workspace = _install(fake_slack)
    connected = await connect_channel_account(channel_stack.api(), "slack", workspace.team)
    try:
        listed = await connection_view(channel_stack.api(port=channel_stack.port_b), connected["connection_id"])
        for view in (connected, listed):
            assert view["account_identity"] == workspace.team
            assert view["details"] == {
                "bot_user_id": workspace.bot_user,
                "team_name": fake_slack.workspaces[workspace.token]["team"],
            }
            assert view["state"] == "connected"
            assert workspace.token not in json.dumps(view)
    finally:
        await _disconnect(channel_stack, connected["connection_id"])


async def test_a_token_slack_refuses_connects_nothing(channel_stack: TaiStack, fake_slack: FakeSlack) -> None:
    workspace = _install(fake_slack)
    fake_slack.calls.answers["auth.test", workspace.token] = VendorAnswer({"ok": False, "error": "invalid_auth"})

    api = channel_stack.api()
    refused = await refused_connect(api, "slack_bot", "paste", {"bot_token": workspace.token})
    assert refused == (400, "Slack bot: invalid_auth")
    assert workspace.team not in await connected_accounts(api, "slack_bot")


async def test_a_token_slack_cannot_be_asked_about_connects_nothing_and_is_told_nowhere(
    channel_stack: TaiStack, fake_slack: FakeSlack
) -> None:
    workspace = _install(fake_slack)
    fake_slack.calls.answers["auth.test", workspace.token] = VendorAnswer(
        {"ok": False, "error": "service_unavailable"}, status=503
    )

    raised = "auth.test returned HTTP 503: error='service_unavailable'"
    await assert_connect_fails(channel_stack, "slack_bot", "paste", {"bot_token": workspace.token}, logged=raised)
    assert workspace.team not in await connected_accounts(channel_stack.api(), "slack_bot")


async def test_a_send_carries_the_token_of_the_connection_it_goes_out_from(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    workspace = _install(fake_slack)

    async def token_of(message: str) -> str:
        async with stack.mcp(port=stack.port_a) as mcp:
            await mcp.call_tool("notify_user", {"message": message, "channel": "slack"})
        return (await wait_one_send(fake_slack, message))["token"]

    async with _sending(stack, workspace):
        assert await token_of(uniq("slack_second")) == workspace.token
    assert await token_of(uniq("slack_first")) == channel_account_fields("slack")["bot_token"]


async def test_a_send_with_no_workspace_to_go_out_from_is_refused_naming_the_setting(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    api = stack.api(port=stack.port_a)
    words = uniq("slack_nowhere")
    before = await account_connection(api, "slack", SLACK_TEAM)
    await name_default_connection(api, "slack", "")
    try:
        async with stack.mcp(port=stack.port_a) as mcp:
            for tool, said in (("notify_user", "message"), ("ask", "question")):
                refused = await mcp.call_tool(tool, {said: words, "channel": "slack"}, raise_on_error=False)
                assert refused.is_error
                assert "is not configured: set CHANNEL_SLACK_DEFAULT_CONNECTION" in tool_content_text(refused)
    finally:
        await name_default_connection(api, "slack", before)
    assert fake_slack.sends_matching(words) == []
    assert not await is_pending(stack, stack.port_b, None, words)


async def test_a_second_workspaces_form_is_opened_and_painted_as_its_own(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    workspace = _install(fake_slack)
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["short", "long"]},
            "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "long"}},
        },
        "required": ["kind"],
    }
    form: dict[str, Any] = {"answer_format": "form", "schema": schema}
    async with _sending(stack, workspace), asked(stack, fake_slack, uniq("slack_own_q"), **form) as (task, post):
        assert post["token"] == workspace.token
        modal = await SlackModal.open(stack, fake_slack, post)
        await modal.change("kind", "long")
        await modal.painted()
        modal.enter("detail", "all of it")
        await modal.submit()
        assert modal.closed
        assert await asyncio.wait_for(task, timeout=15.0) == {"kind": "long", "detail": "all of it"}
    for act in ("views.open", "views.update"):
        assert {call.credential for call in fake_slack.calls.named(act)} == {workspace.token}


async def test_a_reply_and_a_tap_count_only_in_their_questions_workspace_and_conversation(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    workspace = _install(fake_slack)
    question, answer = uniq("slack_place_q"), uniq("slack_place_a")
    async with (
        _connected(stack, workspace),
        asked(stack, fake_slack, question, options=[answer, "no"]) as (task, post),
    ):
        ts = post["ts"]
        elsewhere = {**post, "channel": SLACK_ALLOWED_RECIPIENTS[0]}
        refused = post["blocks"][-1]["elements"][1]
        assert await tap(stack, fake_slack, elsewhere, refused, user="U0BOB") == {"status": "unavailable"}
        # The same thread id in another connected workspace, and in another conversation of the same one.
        await _message(
            stack,
            fake_slack,
            channel=SLACK_DEFAULT_RECIPIENT,
            thread_ts=ts,
            text="no",
            team_id=workspace.team,
            occurred_in=SLACK_TEAM,
        )
        await _message(stack, fake_slack, channel=SLACK_ALLOWED_RECIPIENTS[0], thread_ts=ts, text="no")
        assert await is_pending(stack, stack.port_b, None, question)

        # A person of the other workspace writes in the shared channel the question stands in.
        right = await _message(
            stack,
            fake_slack,
            channel=SLACK_DEFAULT_RECIPIENT,
            thread_ts=ts,
            text=answer,
            occurred_in=workspace.team,
        )
        assert right.json() == {"status": "forwarded"}
        assert await asyncio.wait_for(task, timeout=15.0) == answer


async def test_an_act_slack_did_not_sign_is_refused(channel_stack: TaiStack, fake_slack: FakeSlack) -> None:
    def acted(*, valid: bool) -> SignedInbound:
        return fake_slack.build_interactive(
            signing_secret=signing_secret(channel_stack), payload={"type": "block_actions"}, valid=valid
        )

    signed = acted(valid=True)
    unsigned = SignedInbound(headers={"content-type": signed.headers["content-type"]}, body=signed.body)
    for inbound in (acted(valid=False), unsigned):
        assert (await post_inbound(channel_stack, SLACK_INTERACTIVE_PATH, inbound)).status_code == 401


async def test_an_event_is_taken_once_and_never_from_the_bot_or_an_unconnected_workspace(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question, answer = uniq("slack_once_q"), uniq("slack_once_a")
    async with asked(stack, fake_slack, question) as (task, post):
        reply = {"channel": SLACK_DEFAULT_RECIPIENT, "thread_ts": post["ts"], "text": answer}
        stranger = await _message(stack, fake_slack, **reply, team_id=f"T0{uuid.uuid4().hex[:10].upper()}")
        assert (stranger.status_code, stranger.json()) == (200, {"status": "ignored"})
        echo = await _message(stack, fake_slack, **reply, user=SLACK_BOT_USER)
        assert (echo.status_code, echo.json()) == (200, {"status": "ignored"})
        assert await is_pending(stack, stack.port_b, None, question)

        event_id = f"Ev{uuid.uuid4().hex}"
        first = await _message(stack, fake_slack, **reply, event_id=event_id)
        again = await _message(stack, fake_slack, **reply, event_id=event_id)
        assert [first.json(), again.json()] == [{"status": "forwarded"}, {"status": "duplicate"}]
        assert await asyncio.wait_for(task, timeout=15.0) == answer


@pytest.mark.parametrize("word", ["account_inactive", "invalid_auth", "token_revoked", "token_expired"])
async def test_a_send_slack_refuses_the_token_of_is_written_on_the_connection(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str], word: str
) -> None:
    stack = channel_stack
    workspace = _install(fake_slack)
    message = uniq("slack_refused_send")
    async with _sending(stack, workspace) as connection_id:
        fake_slack.calls.answers["chat.postMessage", workspace.token] = VendorAnswer({"ok": False, "error": word})
        async with stack.mcp(port=stack.port_a) as mcp:
            sent = await mcp.call_tool("notify_user", {"message": message, "channel": "slack"}, raise_on_error=False)
        assert sent.is_error
        await told_out_of_use(stack.api(port=stack.port_b), connection_id, word)
    assert fake_slack.sends_matching(message) == []


async def test_the_probe_writes_a_token_slack_took_back(channel_stack: TaiStack, fake_slack: FakeSlack) -> None:
    workspace = _install(fake_slack)
    async with _connected(channel_stack, workspace) as connection_id:
        fake_slack.calls.answers["auth.test", workspace.token] = VendorAnswer({"ok": False, "error": "token_revoked"})
        await told_out_of_use(channel_stack.api(port=channel_stack.port_b), connection_id, "token_revoked")


async def test_a_tokens_revoked_event_is_written_on_the_connection_of_the_bot_it_names(
    channel_stack: TaiStack, fake_slack: FakeSlack
) -> None:
    stack = channel_stack
    workspace = _install(fake_slack)
    async with _connected(stack, workspace) as connection_id:
        on_b = stack.api(port=stack.port_b)
        await _tokens_revoked(stack, fake_slack, workspace, "U0OTHERBOT")
        assert (await connection_view(on_b, connection_id))["state"] == "connected"

        await _tokens_revoked(stack, fake_slack, workspace, workspace.bot_user)
        await told_out_of_use(on_b, connection_id, _TOKENS_REVOKED)
        # A connection in error serves nothing more.
        late = await _message(
            stack, fake_slack, channel=SLACK_DEFAULT_RECIPIENT, thread_ts="1.1", text="hi", team_id=workspace.team
        )
        assert (late.status_code, late.json()) == (200, {"status": "ignored"})


async def test_a_tap_and_a_submit_of_a_workspace_out_of_use_reach_nobody(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    workspace = _install(fake_slack)
    question = uniq("slack_unserved_q")
    schema = {"type": "object", "properties": {"label": {"type": "string"}}}
    async with (
        _sending(stack, workspace) as connection_id,
        asked(stack, fake_slack, question, answer_format="form", schema=schema) as (_task, post),
    ):
        modal = await SlackModal.open(stack, fake_slack, post)
        await _tokens_revoked(stack, fake_slack, workspace, workspace.bot_user)
        await told_out_of_use(stack.api(port=stack.port_b), connection_id, _TOKENS_REVOKED)

        assert await tap(stack, fake_slack, post, open_button(post), user="U0BOB") == {"status": "ignored"}
        submitted = {"type": "view_submission", "user": {"id": modal.user}, "view": fake_slack.views[-1]}
        assert (await interact(stack, fake_slack, submitted)).json() == {"status": "ignored"}
        assert await is_pending(stack, stack.port_b, None, question)


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        pytest.param(None, "revoked", id="revoked"),
        pytest.param(VendorAnswer({"ok": False, "error": "token_revoked"}), "failed", id="refused"),
    ],
)
async def test_a_disconnect_revokes_the_token_and_ends_the_connection(
    channel_stack: TaiStack, fake_slack: FakeSlack, answer: VendorAnswer | None, outcome: str
) -> None:
    stack = channel_stack
    workspace = _install(fake_slack)
    if answer is not None:
        fake_slack.calls.answers["auth.revoke", workspace.token] = answer
    connection_id = (await connect_channel_account(stack.api(), "slack", workspace.team))["connection_id"]

    ended = await _disconnect(stack, connection_id)
    assert (ended["connection_id"], ended["vendor_revocation"]) == (connection_id, outcome)
    assert len(fake_slack.calls.named("auth.revoke", workspace.token)) == 1
    listed = await connections_of(stack.api(port=stack.port_b), "slack_bot")
    assert connection_id not in {view["connection_id"] for view in listed}
    late = await _message(
        stack, fake_slack, channel=SLACK_DEFAULT_RECIPIENT, thread_ts="1.1", text="hi", team_id=workspace.team
    )
    assert (late.status_code, late.json()) == (200, {"status": "ignored"})
    tapped = {
        "type": "block_actions",
        "team": {"id": workspace.team},
        "user": {"id": SLACK_PARTICIPANT_USER},
        "container": {"type": "message", "channel_id": SLACK_DEFAULT_RECIPIENT, "message_ts": "1.1"},
        "actions": [{"action_id": "tai42_select:0", "value": "yes", "action_ts": "1.1"}],
    }
    assert (await interact(stack, fake_slack, tapped)).json() == {"status": "ignored"}
