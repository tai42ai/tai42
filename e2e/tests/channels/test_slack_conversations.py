"""A Slack conversation a session talks in, a channel on no recipient list: every way of answering counts there.

The session's turn asks what its message orders, and its reply is the ask's result: a text question is answered by a
reply in its thread, a choice by a tap on its button, and a form by the modal its button opens.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.api_routes import route_opened_session
from tai42_e2e.channel_doors import SLACK_INBOUND_PATH, post_inbound
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import SLACK_TEAM, FakeSlack
from tai42_e2e.connections import connected_account
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import INPUT_CALLS, close, template
from tai42_e2e.stack import TaiStack

from ._slack_support import SLACK_NEEDS, SlackModal, signing_secret, tap

pytestmark = [
    pytest.mark.leg("mock", "slack"),
    pytest.mark.needs(
        *SLACK_NEEDS,
        "kind:identity",
        "store:redis",
        "setting:agent-kind:e2e-fake-kind",
        "setting:conversations:redis",
        "setting:seeded-access-control",
        "setting:tool:ask",
    ),
]


async def test_a_reply_a_tap_and_a_form_answer_in_a_conversation_no_list_names(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    channel = f"C0{uuid.uuid4().hex[:10].upper()}"
    runs_as, _token = await mint_admin_key(api, uniq)
    agent = await template(api, uniq, tools=["ask"], kind_settings=INPUT_CALLS)

    async def said(text: str, *, thread_ts: str = "1700000000.000100") -> dict[str, Any]:
        inbound = fake_slack.build_inbound(
            signing_secret=signing_secret(stack),
            channel=channel,
            thread_ts=thread_ts,
            text=text,
            event_id=f"Ev{uuid.uuid4().hex}",
        )
        taken = await post_inbound(stack, SLACK_INBOUND_PATH, inbound)
        assert taken.status_code == 200, taken.text
        return taken.json()

    async def result(answer: str) -> Any:
        """The answer the turn's reply tells, the one message of the conversation that carries ``answer``."""
        reply = await wait_one_send(fake_slack, answer, deadline=30.0)
        assert reply["channel"] == channel
        return json.loads(reply["text"])["result"]["answer"]

    async with recording_route(
        api,
        uniq("slack-talk-route").replace("_", "-"),
        channel="slack",
        connection_id=await connected_account(api, "slack", SLACK_TEAM),
        target_kind="agent",
        target_name=agent,
        runs_as=runs_as,
    ) as route:

        async def asked(**ask: Any) -> dict[str, Any]:
            """The post of the question a new message has the session ask, once the session waits on it."""
            question = uniq("slack-talk-q")
            await said(json.dumps({"tool": "ask", "arguments": {"question": question, **ask}}))
            post = await wait_one_send(fake_slack, question, deadline=30.0)
            assert post["channel"] == channel
            await state(api, await route_opened_session(api, route), "waiting")
            return post

        try:
            typed = uniq("slack-talk-typed")
            assert await said(typed, thread_ts=(await asked())["ts"]) == {"status": "forwarded"}
            assert await result(typed) == typed

            picked = uniq("slack-talk-picked")
            choice = await asked(answer_format="select", options=[uniq("slack-talk-other"), picked])
            (buttons,) = [block["elements"] for block in choice["blocks"] if block["type"] == "actions"]
            assert await tap(stack, fake_slack, choice, buttons[1], user="U0ALICE") == {"status": "forwarded"}
            assert await result(picked) == picked

            entered = uniq("slack-talk-entered")
            schema = {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}
            form = await asked(answer_format="form", schema=schema)
            modal = await SlackModal.open(stack, fake_slack, form)
            modal.enter("label", entered)
            await modal.submit()
            assert modal.closed
            assert await result(entered) == {"label": entered}
        finally:
            await close(api, await route_opened_session(api, route))
