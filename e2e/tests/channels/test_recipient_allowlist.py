"""The recipient allowlist, end to end, per medium.

An allowlisted caller-supplied recipient is delivered to (and its reply routes
home); an unlisted one is refused BEFORE any provider call — fail closed, nothing
sent, the blocked ask pruned. The empty-recipient / recipient-without-channel
rejections are skeleton-validation paths covered offline, not repeated here."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_doors import post_inbound
from tai42_e2e.pending_asks import find_pending, is_pending
from tai42_e2e.recorded_sends import wait_one_send

from ._support import STUB_DELIVERY_CASES, ChannelCase, tool_content_text

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:channels:telegram",
        "kind:channels:slack",
        "kind:channels:twilio",
        "topology:replicas",
        "helper:channel-fake:telegram",
        "helper:channel-fake:slack",
        "helper:channel-fake:twilio",
        "setting:channel-inbound-secrets",
        "setting:channel-allowed-recipients",
        "setting:TAI_PUBLIC_BASE_URL",
    ),
]


@STUB_DELIVERY_CASES
async def test_allowlisted_recipient_is_delivered_to(channel_case: ChannelCase, uniq: Callable[[str], str]) -> None:
    case = channel_case
    stack = case.stack
    question = uniq(f"{case.name}_q")
    answer = uniq(f"{case.name}_a")

    ask_task = asyncio.create_task(
        ask_over(
            stack.mcp(port=stack.port_a),
            {"question": question, "channel": case.name, "recipient": case.allowlisted_recipient},
        )
    )
    try:
        record = await wait_one_send(case, question)
        assert case.outbound_recipient(record) == case.allowlisted_recipient

        # The in-app add frame carries the caller-supplied delivery recipient verbatim
        # (a WHERE, echoed present-value onto the stream for display).
        add = await find_pending(stack, stack.port_a, None, question)
        assert add["recipient"] == case.allowlisted_recipient

        # An allowlisted non-default recipient's reply routes home too.
        reply = case.build_reply(record, answer, recipient=case.allowlisted_recipient)
        case.assert_inbound_forwarded(await post_inbound(stack, case.inbound_path, reply))
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_wait(ask_task)

    assert resolved == answer
    # Exactly one send to the allowlisted recipient, ever (no duplicate delivery).
    assert len(case.sends_matching(question)) == 1


async def test_unlisted_recipient_fails_closed(channel_case: ChannelCase, uniq: Callable[[str], str]) -> None:
    case = channel_case
    stack = case.stack
    question = uniq(f"{case.name}_q")

    async with stack.mcp(port=stack.port_a) as mcp:
        result = await mcp.call_tool(
            "ask",
            {"question": question, "channel": case.name, "recipient": case.unlisted_recipient},
            raise_on_error=False,
        )

    # The tool fails LOUDLY, carrying the stable refusal substring (the exception
    # class does not survive MCP serialization; the message does).
    assert result.is_error
    assert f"is not on {case.allowlist_env}" in tool_content_text(result)
    # Fail closed: nothing was sent, and the pruned question is pending nowhere.
    assert case.sends_matching(question) == []
    assert not await is_pending(stack, stack.port_a, None, question)
    assert not await is_pending(stack, stack.port_b, None, question)
