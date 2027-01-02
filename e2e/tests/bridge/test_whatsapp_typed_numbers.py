"""A number a caller types is one person on WhatsApp, however it is spelled.

A person's address is the spelling Meta names them by, the bare digits of ``from``. A question or a notice whose
recipient was typed with ``+``, spaces, hyphens or parentheses goes out in ``to`` as typed, and all the platform keeps
of it stands under the digits: the pair the question holds, the contact a template may reach, the conversation the
send is recorded in, and the check that a send from a run is into the conversation the run answers. Where Meta names
the number by other digits than those typed, the send is kept under Meta's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over, told_withdrawn, withdrawn_ask_over
from tai42_e2e.echo_routes import echo_route
from tai42_e2e.fresh_digits import as_typed, fresh_digits
from tai42_e2e.manifests import BRIDGE_WHATSAPP_PHONE_ID
from tai42_e2e.pending_asks import pending_items
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e_waiting import wait_for_async

from ._bridge_support import BridgeHarness, post_whatsapp_text, route_thread_id, tool_text, transcript_path

pytestmark = [
    pytest.mark.needs(
        "kind:channels:whatsapp",
        "kind:identity",
        "helper:whatsapp",
        "setting:seeded-access-control",
        "topology:replicas",
    ),
    pytest.mark.leg("mock", "whatsapp"),
    pytest.mark.usefixtures("bridge_default_accounts"),
]


async def _origins(bridge: BridgeHarness, route_name: str, wa_id: str) -> list[str]:
    """Where each record of the route's one conversation, ``wa_id``'s, came from, oldest first."""
    thread_id = await route_thread_id(bridge, route_name, wa_id)
    items = (await bridge.api().get(transcript_path(route_name, thread_id, order="asc")))["items"]
    return [item["origin"] for item in items]


@pytest.mark.needs("kind:interactions", "setting:tool:ask")
async def test_a_question_to_a_typed_number_holds_and_answers_the_person_meta_names(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    wa_id = fresh_digits(13)
    withdrawn, question, answer = uniq("typed-q1"), uniq("typed-q2"), uniq("typed-a")

    def ask(text: str, call: Callable[..., Coroutine[Any, Any, object]] = ask_over) -> asyncio.Task[object]:
        mcp = bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token)
        return asyncio.create_task(call(mcp, {"question": text, "channel": "whatsapp", "recipient": as_typed(wa_id)}))

    tasks = [ask(withdrawn, withdrawn_ask_over)]
    try:
        assert (await wait_one_send(bridge.fake_whatsapp, withdrawn))["to"] == as_typed(wa_id)
        (pending,) = [item for item in await pending_items(bridge.api()) if item["question"] == withdrawn]
        await bridge.api().post(f"/api/interactions/{pending['interaction_id']}/cancel")
        await told_withdrawn(tasks[0], pending["interaction_id"])

        # A person holds one question at a time: the second goes out only if the withdrawal let go of the first.
        tasks.append(ask(question))
        assert (await wait_one_send(bridge.fake_whatsapp, question))["to"] == as_typed(wa_id)
        await post_whatsapp_text(
            bridge, answer, phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=wa_id, port=bridge.stack.port_b
        )
        assert await asyncio.wait_for(tasks[1], timeout=15.0) == answer
    finally:
        for task in tasks:
            await cancel_and_wait(task)


@pytest.mark.needs("probe-tools", "setting:conversations", "setting:router:notifications", "setting:tool:notify_user")
async def test_a_template_to_a_typed_number_reaches_the_known_contact_and_joins_their_conversation(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    wa_id = fresh_digits(13)
    account = await bridge.connection_id("whatsapp", BRIDGE_WHATSAPP_PHONE_ID)
    async with echo_route(bridge.api(), uniq, channel="whatsapp", connection_id=account) as route_name:
        hello = uniq("typed-hello")
        await post_whatsapp_text(
            bridge, hello, phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=wa_id, port=bridge.stack.port_b
        )
        await wait_one_send(bridge.fake_whatsapp, hello)

        # The number is on no allowlist: the template goes out for the person's own message alone.
        template = uniq("typed-template")
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "notify_user",
                {
                    "message": f"{template} body",
                    "channel": "whatsapp",
                    "recipient": as_typed(wa_id),
                    "template": {"name": template, "language": "en_US"},
                },
            )
        assert "notification sent via 'whatsapp'" in tool_text(result)
        (sent,) = bridge.fake_whatsapp.payloads_matching(template)
        assert (sent["type"], sent["to"]) == ("template", as_typed(wa_id))

        assert await _origins(bridge, route_name, wa_id) == ["client", "send"]


@pytest.mark.needs("probe-tools", "setting:conversations", "setting:router:notifications", "setting:tool:notify_user")
async def test_a_notice_is_kept_under_the_number_meta_names_where_the_person_writes_from(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    typed, named = fresh_digits(13), fresh_digits(12)
    bridge.fake_whatsapp.respelled[typed] = named
    notice, answer = uniq("respelled-notice"), uniq("respelled-answer")
    account = await bridge.connection_id("whatsapp", BRIDGE_WHATSAPP_PHONE_ID)
    async with echo_route(bridge.api(), uniq, channel="whatsapp", connection_id=account) as route_name:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            await mcp.call_tool("notify_user", {"message": notice, "channel": "whatsapp", "recipient": as_typed(typed)})
        assert (await wait_one_send(bridge.fake_whatsapp, notice))["to"] == as_typed(typed)
        assert await _origins(bridge, route_name, named) == ["send"]

        await post_whatsapp_text(
            bridge, answer, phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=named, port=bridge.stack.port_b
        )
        assert (await wait_one_send(bridge.fake_whatsapp, answer))["to"] == named
        assert await _origins(bridge, route_name, named) == ["send", "client"]


@pytest.mark.needs("setting:conversations", "setting:router:notifications", "setting:tool:notify_user")
async def test_a_run_notifying_its_person_by_a_typed_number_notifies_from_their_conversation(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    wa_id = fresh_digits(13)
    # Not the default account, so a notice taken for one to somebody else leaves from another number.
    identity = fresh_digits(15)
    route_name, runs_as = uniq("typed-notice").replace("_", "-"), uniq("typed-notice-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool="notify_user",
        runs_as=runs_as,
        channel="whatsapp",
        our_identity=identity,
        start_expr=f'{{message: .message, channel: "whatsapp", recipient: "{as_typed(wa_id)}"}}',
        reply_expr="null",
    )

    notice = uniq("typed-run-notice")
    await post_whatsapp_text(bridge, notice, phone_number_id=identity, wa_id=wa_id, port=bridge.stack.port_b)

    sent = await wait_one_send(bridge.fake_whatsapp, notice)
    assert (sent["phone_number_id"], sent["to"]) == (identity, as_typed(wa_id))

    async def kept_with_their_message() -> bool:
        return await _origins(bridge, route_name, wa_id) == ["client", "send"]

    await wait_for_async(
        kept_with_their_message, deadline=15.0, message="the notice was never kept in the person's conversation"
    )


@pytest.mark.needs("kind:interactions", "probe-tools", "setting:conversations", "store:redis")
async def test_a_run_asking_its_person_by_a_typed_number_asks_from_their_conversation(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    wa_id = fresh_digits(13)
    # Not the default account, so a question taken for one to somebody else leaves from another number.
    identity = fresh_digits(15)
    runs_as = uniq("typed-run-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    typed = '("+" + .sender[0:4] + " " + .sender[4:7] + "-" + .sender[7:])'
    await bridge.create_tool_channel_route(
        route_name=uniq("typed-run").replace("_", "-"),
        tool="e2e_tool_target_park",
        runs_as=runs_as,
        channel="whatsapp",
        our_identity=identity,
        start_expr=f'{{marker: .message, channel: "whatsapp", recipient: {typed}}}',
        reply_expr=".result.answer",
    )

    question, answer = uniq("typed-run-q"), uniq("typed-run-a")
    await post_whatsapp_text(bridge, question, phone_number_id=identity, wa_id=wa_id, port=bridge.stack.port_b)
    asked = await wait_one_send(bridge.fake_whatsapp, question)
    assert (asked["phone_number_id"], asked["to"]) == (identity, f"+{wa_id[:4]} {wa_id[4:7]}-{wa_id[7:]}")

    # The person's message answers the question, and the resumed run replies to them on the same number.
    await post_whatsapp_text(bridge, answer, phone_number_id=identity, wa_id=wa_id, port=bridge.stack.port_b)
    replied = await wait_one_send(bridge.fake_whatsapp, answer, deadline=40.0)
    assert (replied["phone_number_id"], replied["to"]) == (identity, wa_id)
