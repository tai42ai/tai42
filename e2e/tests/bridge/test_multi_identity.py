"""Multi-identity: two routed numbers under one fake twilio account.

Each deployment number is its own conversation route; an inbound to one fires that route's
turn and the answer leaves FROM that number, never the other's, and names that number's own
status address, whose receipt, ``delivered`` or ``read``, settles the answer's record.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.channel_doors import TWILIO_INBOUND_PATH, post_inbound, twilio_status_path
from tai42_e2e.manifests import (
    BRIDGE_TWILIO_CLIENT,
    BRIDGE_TWILIO_CLIENT_B,
    BRIDGE_TWILIO_FROM,
    BRIDGE_TWILIO_FROM_B,
)
from tai42_e2e.recorded_sends import wait_one_send

from ._bridge_support import BridgeHarness, answer_record, post_twilio_status, wait_record_status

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
    pytest.mark.leg("mock", "twilio"),
]


async def _settled_by_its_own_address(
    bridge: BridgeHarness, route_name: str, send: dict[str, Any], answer: str
) -> None:
    """``send`` names the status address of the number it left from, and the receipt posted there settles its record."""
    origin = bridge.stack.origin(bridge.stack.port_b)
    assert send["status_callback"] == f"{origin}{twilio_status_path(send['from'])}"
    record = await answer_record(bridge, route_name, answer)
    assert record is not None, f"no record on {route_name} answers {answer!r}"
    await wait_record_status(bridge, route_name, record["message_id"], {"delivered"})


async def test_two_numbers_each_reply_from_their_own_identity(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    exec_a = uniq("l6-exec-a")
    exec_b = uniq("l6-exec-b")
    agent_a = await bridge.session_target(exec_a)
    agent_b = await bridge.session_target(exec_b)
    route_a = uniq("l6-route-a").replace("_", "-")
    route_b = uniq("l6-route-b").replace("_", "-")
    await bridge.create_channel_route(
        route_name=route_a, agent=agent_a, runs_as=exec_a, channel="twilio", our_identity=BRIDGE_TWILIO_FROM
    )
    await bridge.create_channel_route(
        route_name=route_b,
        agent=agent_b,
        runs_as=exec_b,
        channel="twilio",
        our_identity=BRIDGE_TWILIO_FROM_B,
    )

    answer_a = uniq("l6-a")
    answer_b = uniq("l6-b")
    port = bridge.stack.port_b

    inbound_a = bridge.twilio_inbound(
        our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, text=f"from-a {answer_a}", port=port
    )
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound_a, port=port)).status_code == 204
    send_a = await wait_one_send(bridge.fake_twilio, answer_a)
    assert send_a["from"] == BRIDGE_TWILIO_FROM
    assert send_a["to"] == BRIDGE_TWILIO_CLIENT
    await _settled_by_its_own_address(bridge, route_a, send_a, answer_a)

    # This one is reported opened alone, which says it arrived.
    bridge.fake_twilio.receipts.withhold(answer_b)
    inbound_b = bridge.twilio_inbound(
        our_identity=BRIDGE_TWILIO_FROM_B, client=BRIDGE_TWILIO_CLIENT_B, text=f"from-b {answer_b}", port=port
    )
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound_b, port=port)).status_code == 204
    send_b = await wait_one_send(bridge.fake_twilio, answer_b)
    assert send_b["from"] == BRIDGE_TWILIO_FROM_B
    assert send_b["to"] == BRIDGE_TWILIO_CLIENT_B
    await post_twilio_status(bridge, send_b, "read")
    await _settled_by_its_own_address(bridge, route_b, send_b, answer_b)
