"""Channel conversation round-trip (twilio fake, WhatsApp-shaped addresses).

An uncorrelated inbound webhook routes to the bridge, runs the turn of the address's session of
the fake kind, and the answer is sent back FROM the texted identity, TO the human; a second
inbound on the same pair is answered the same way.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.settings import HarnessSettings

from ._bridge_support import (
    TWILIO_INBOUND_PATH,
    BridgeHarness,
    default_twilio_identity,
    post_inbound,
)

# FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL, not in CI.
pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "helper:twilio",
        "setting:agent-kind:e2e-fake-kind",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio"),
        reason="FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL",
    ),
]


async def test_twilio_bridge_round_trip(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    identity = default_twilio_identity()
    client = BRIDGE_TWILIO_CLIENT
    route_name = uniq("l1-route").replace("_", "-")
    runs_as = uniq("l1-exec")
    agent = await bridge.session_target(runs_as)
    await bridge.create_channel_route(
        route_name=route_name,
        agent=agent,
        runs_as=runs_as,
        channel="twilio",
        our_identity=identity,
    )

    answer1 = uniq("ans1")
    answer2 = uniq("ans2")
    port = bridge.stack.port_b
    inbound1 = bridge.twilio_inbound(our_identity=identity, client=client, text=f"Noted: {answer1}", port=port)
    resp1 = await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound1, port=port)
    assert resp1.status_code == 204, resp1.text

    send1 = await wait_one_send(bridge.fake_twilio, answer1)
    # Delivered back FROM the texted identity (the deployment number), TO the human.
    assert send1["from"] == identity
    assert send1["to"] == client

    inbound2 = bridge.twilio_inbound(our_identity=identity, client=client, text=f"Recalling {answer2}", port=port)
    resp2 = await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound2, port=port)
    assert resp2.status_code == 204, resp2.text

    send2 = await wait_one_send(bridge.fake_twilio, answer2)
    assert (send2["from"], send2["to"]) == (identity, client)
