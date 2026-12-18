"""Async-failure: a 2xx send then a ``failed`` delivery-status webhook flips the record.

A bridge answer is accepted by the provider (the send is captured), leaving the record
``provisional`` awaiting an out-of-band receipt; a genuinely-signed ``failed`` status webhook
then drives it terminal ``failed`` and it surfaces on the route owner's failed-delivery listing. Both
providers carry the same out-of-band receipt path.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.manifests import (
    BRIDGE_TWILIO_CLIENT,
    BRIDGE_TWILIO_FROM,
    BRIDGE_WHATSAPP_CLIENT,
    BRIDGE_WHATSAPP_PHONE_ID,
)
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.settings import HarnessSettings

from ._bridge_support import (
    TWILIO_INBOUND_PATH,
    TWILIO_STATUS_PATH,
    WHATSAPP_INBOUND_PATH,
    BridgeHarness,
    drive_status_to_failed,
    post_inbound,
)

# One test drives FakeTwilio, the other FakeWhatsApp, so this module is the mock leg for the
# 'twilio' and 'whatsapp' seams; either selection real steps it aside, the real legs running under
# TAI_E2E_REAL, not in CI.
pytestmark = [
    pytest.mark.needs(
        "kind:identity",
        "setting:agent-kind:e2e-fake-kind",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio") or HarnessSettings().is_real("whatsapp"),
        reason="the channel stubs are the 'twilio'/'whatsapp' mock leg; real under TAI_E2E_REAL",
    ),
]


@pytest.mark.needs("kind:channels:twilio", "helper:twilio")
async def test_twilio_failed_status_flips_the_record(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    identity = BRIDGE_TWILIO_FROM
    client = BRIDGE_TWILIO_CLIENT
    exec_key = uniq("l9-tw-exec")
    agent = await bridge.session_target(exec_key)
    route_name = uniq("l9-tw-route").replace("_", "-")
    await bridge.create_channel_route(
        route_name=route_name, agent=agent, runs_as=exec_key, channel="twilio", our_identity=identity
    )
    port = bridge.stack.port_b

    answer = uniq("l9-tw")
    # The test posts this send's status itself; an automatic ``delivered`` would settle it first.
    bridge.fake_twilio.receipts.withhold(answer)
    inbound = bridge.twilio_inbound(our_identity=identity, client=client, text=f"tw {answer}", port=port)
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)).status_code == 204
    send = await wait_one_send(bridge.fake_twilio, answer)

    async def post_failed() -> object:
        status = bridge.twilio_status(message_sid=send["sid"], status="failed", port=port)
        return await post_inbound(bridge.stack, TWILIO_STATUS_PATH, status, port=port)

    item = await drive_status_to_failed(bridge, post_failed, send["sid"])
    assert item["delivery_status"] == "failed"
    # The turn itself answered; only its delivery failed.
    assert item["answer_status"] == "answered"
    assert item["door"] == "channel:twilio"


@pytest.mark.needs("kind:channels:whatsapp", "helper:whatsapp")
async def test_whatsapp_failed_status_flips_the_record(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    identity = BRIDGE_WHATSAPP_PHONE_ID
    client = BRIDGE_WHATSAPP_CLIENT
    exec_key = uniq("l9-wa-exec")
    agent = await bridge.session_target(exec_key)
    route_name = uniq("l9-wa-route").replace("_", "-")
    await bridge.create_channel_route(
        route_name=route_name,
        agent=agent,
        runs_as=exec_key,
        channel="whatsapp",
        our_identity=identity,
    )
    port = bridge.stack.port_b

    answer = uniq("l9-wa")
    # The test posts this send's status itself; an automatic ``delivered`` would settle it first.
    bridge.fake_whatsapp.receipts.withhold(answer)
    inbound = bridge.whatsapp_inbound(phone_number_id=identity, wa_id=client, text=f"wa {answer}")
    assert (await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, inbound, port=port)).status_code == 200
    send = await wait_one_send(bridge.fake_whatsapp, answer)

    async def post_failed() -> object:
        status = bridge.whatsapp_status(
            phone_number_id=identity, wamid=send["wamid"], status="failed", recipient_id=client
        )
        return await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, status, port=port)

    item = await drive_status_to_failed(bridge, post_failed, send["wamid"])
    assert item["delivery_status"] == "failed"
    assert item["answer_status"] == "answered"
    assert item["door"] == "channel:whatsapp"
