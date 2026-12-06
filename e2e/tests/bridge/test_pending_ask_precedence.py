"""Precedence: a pending ask question wins over a bridge turn.

With a pending ask on a routed number pair, the human's reply resolves the ASK
(existing correlation behavior), NOT a bridge turn; a follow-up uncorrelated message on the
same pair then starts a bridge turn.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.settings import HarnessSettings

from ._bridge_support import TWILIO_INBOUND_PATH, BridgeHarness, default_twilio_identity, post_inbound

# FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL, not in CI.
pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "helper:twilio",
        "setting:agent-kind:e2e-fake-kind",
        "setting:conversations",
        "setting:seeded-access-control",
        "setting:tool:ask",
        "topology:replicas",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio"),
        reason="FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL",
    ),
]


async def test_pending_ask_resolves_then_uncorrelated_starts_a_turn(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    identity = default_twilio_identity()
    client = BRIDGE_TWILIO_CLIENT
    route_name = uniq("l2-route").replace("_", "-")
    runs_as = uniq("l2-exec")
    agent = await bridge.session_target(runs_as)
    await bridge.create_channel_route(
        route_name=route_name,
        agent=agent,
        runs_as=runs_as,
        channel="twilio",
        our_identity=identity,
    )

    question = uniq("l2-q")
    ask_answer = uniq("l2-ans")

    # ask delivers over twilio to the operator default recipient (the same human)
    # from the deployment number — a Tier-2 pending correlation on that pair.
    ask_task = asyncio.create_task(
        ask_over(
            bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token),
            {"question": question, "channel": "twilio"},
        )
    )
    try:
        await wait_one_send(bridge.fake_twilio, question)
        # The reply is a correlation HIT — it resolves the pending ASK, never the bridge.
        reply = bridge.twilio_inbound(our_identity=identity, client=client, text=ask_answer, port=bridge.stack.port_b)
        resp = await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 204, resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_wait(ask_task)

    assert resolved == ask_answer

    # A follow-up uncorrelated message on the same pair (no pending now) DOES start a turn.
    bridge_answer = uniq("l2-bridge")
    follow_up = bridge.twilio_inbound(
        our_identity=identity, client=client, text=f"bridged {bridge_answer}", port=bridge.stack.port_b
    )
    resp2 = await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, follow_up, port=bridge.stack.port_b)
    assert resp2.status_code == 204, resp2.text

    send = await wait_one_send(bridge.fake_twilio, bridge_answer)
    assert send["from"] == identity
    assert send["to"] == client
    # The ask's reply reached no session: the session answers its inputs in order, so an
    # answered follow-up means the reply would have been answered back before it.
    assert bridge.fake_twilio.sends_matching(ask_answer) == []
