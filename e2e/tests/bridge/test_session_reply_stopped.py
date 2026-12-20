"""A session's reply the platform stops part-way at its address.

A route-opened session of the fake kind answers a long text back in several parts. Where the channel refuses a part
with a typed refusal, or an earlier part's delivery receipt reports ``FAILED``, the parts not yet sent go unsent, the
reply's record ends ``failed`` and the sender reads the route's ``error`` text after the parts that went. The reply of
a turn the session's engine opened, stopped the same way, sends no notice: no participant sent that turn.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.manifests import BRIDGE_WHATSAPP_PHONE_ID_C
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import events_named
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.waiting import wait_for_async

from ._bridge_support import (
    WHATSAPP_INBOUND_PATH,
    BridgeHarness,
    drive_status_to_failed,
    post_inbound,
    post_twilio_text,
    wait_channel_send_count,
    wait_record_status,
)

pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:channels:whatsapp",
        "kind:identity",
        "helper:twilio",
        "helper:whatsapp",
        "setting:agent-kind:e2e-fake-kind",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio") or HarnessSettings().is_real("whatsapp"),
        reason="FakeTwilio + FakeWhatsApp are the 'twilio'/'whatsapp' mock leg; the real legs run under TAI_E2E_REAL",
    ),
]

# Enough tokens to split a twilio reply (1600 characters a part) into several parts, the marker in every part.
_TWILIO_TOKENS = 500
# Enough tokens to split a whatsapp reply (4096 characters a part) into several parts.
_WHATSAPP_TOKENS = 450


def _random_address() -> str:
    return f"+1555{secrets.randbelow(10**7):07d}"


def _long_text(marker: str, tokens: int) -> str:
    return " ".join(f"{marker}-{index:04d}" for index in range(tokens))


async def _route(
    bridge: BridgeHarness, uniq: Callable[[str], str], *, channel: str, identity: str, **fields: Any
) -> str:
    """A channel route onto a template of the fake kind with the template ``fields`` given; its name."""
    runs_as = uniq("stop-exec")
    agent = await bridge.session_target(runs_as, **fields)
    route_name = uniq("stop-route").replace("_", "-")
    await bridge.create_channel_route(
        route_name=route_name, agent=agent, runs_as=runs_as, channel=channel, our_identity=identity
    )
    return route_name


async def _reply_id(bridge: BridgeHarness, route_name: str, marker: str) -> str:
    """The record id of the route-opened session's ``message.final`` carrying ``marker``."""

    async def logged() -> str | None:
        for session in await bridge.route_sessions(route_name):
            for final in await events_named(bridge.api(), session["id"], "message.final"):
                if marker in final["data"]["text"]:
                    return f"session-{session['id']}-{final['seq']}"
        return None

    return await wait_for_async(logged, deadline=SESSION_DEADLINE, message=f"no final of route {route_name} logged")


def _refuse_after_the_first_part(bridge: BridgeHarness, marker: str) -> Callable[[], Any]:
    async def refuse() -> None:
        # The stub has already kept the part it refuses; every other send is let through.
        if marker in bridge.fake_twilio.messages[-1]["body"] and len(bridge.fake_twilio.sends_matching(marker)) >= 2:
            raise RuntimeError("the twilio stub refuses every part after the first")

    return refuse


async def test_a_part_the_channel_refuses_stops_the_reply_and_the_sender_reads_error(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    identity = _random_address()
    client = _random_address()
    route_name = await _route(bridge, uniq, channel="twilio", identity=identity)
    marker = uniq("stop-typed")
    bridge.fake_twilio.send_barrier = _refuse_after_the_first_part(bridge, marker)
    try:
        await post_twilio_text(
            bridge, _long_text(marker, _TWILIO_TOKENS), our_identity=identity, client=client, port=bridge.stack.port_b
        )
        reply_id = await _reply_id(bridge, route_name, marker)
        record = await wait_record_status(bridge, route_name, reply_id, {"failed"}, deadline=SESSION_DEADLINE)
        notice = await wait_one_send(bridge.fake_twilio, ERROR_ANSWER_TEXT)
    finally:
        bridge.fake_twilio.send_barrier = None

    (first, _refused) = await wait_channel_send_count(bridge.fake_twilio, marker, 2)
    assert record["sends"] == [{"part": 0, "chars": len(first["body"]), "provider_message_ids": [first["sid"]]}]
    assert notice["to"] == client
    to_client = [send for send in bridge.fake_twilio.messages if send.get("to") == client]
    assert to_client[-1]["body"] == ERROR_ANSWER_TEXT


async def test_a_part_whose_receipt_failed_stops_the_reply_and_the_sender_reads_error(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    identity = BRIDGE_WHATSAPP_PHONE_ID_C
    client = f"1650{secrets.randbelow(10**9):09d}"
    route_name = await _route(bridge, uniq, channel="whatsapp", identity=identity)
    marker = uniq("stop-receipt")
    # The test posts the first part's status itself; an automatic ``delivered`` would release the next part.
    bridge.fake_whatsapp.receipts.withhold(marker)
    inbound = bridge.whatsapp_inbound(phone_number_id=identity, wa_id=client, text=_long_text(marker, _WHATSAPP_TOKENS))
    assert (await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, inbound)).status_code == 200
    (first,) = await wait_channel_send_count(bridge.fake_whatsapp, marker, 1, deadline=SESSION_DEADLINE)

    async def post_failed() -> object:
        status = bridge.whatsapp_status(
            phone_number_id=identity, wamid=first["wamid"], status="failed", recipient_id=client
        )
        return await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, status)

    failed = await drive_status_to_failed(bridge, post_failed, first["wamid"])

    assert failed["message_id"] == await _reply_id(bridge, route_name, marker)
    assert failed["delivery_status"] == "failed"
    assert [part["provider_message_ids"] for part in failed["sends"]] == [[first["wamid"]]]
    notice = await wait_one_send(bridge.fake_whatsapp, ERROR_ANSWER_TEXT)
    assert notice["to"] == client
    assert len(bridge.fake_whatsapp.sends_matching(marker)) == 1


async def test_an_engine_turn_s_reply_stopped_part_way_sends_no_notice(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    identity = _random_address()
    client = _random_address()
    marker = uniq("stop-engine")
    # The engine opens a turn of its own once the opening message's turn ended, its answer ``engine: <its event>``: a
    # long one.
    route_name = await _route(
        bridge,
        uniq,
        channel="twilio",
        identity=identity,
        keep_running=True,
        kind_settings={"engine_event": _long_text(marker, _TWILIO_TOKENS), "engine_event_at": "between_turns"},
    )
    bridge.fake_twilio.send_barrier = _refuse_after_the_first_part(bridge, marker)
    try:
        await post_twilio_text(bridge, uniq("wake"), our_identity=identity, client=client, port=bridge.stack.port_b)
        reply_id = await _reply_id(bridge, route_name, marker)
        record = await wait_record_status(bridge, route_name, reply_id, {"failed"}, deadline=SESSION_DEADLINE)
    finally:
        bridge.fake_twilio.send_barrier = None

    assert len(record["sends"]) == 1
    assert [send for send in bridge.fake_twilio.sends_matching(ERROR_ANSWER_TEXT) if send.get("to") == client] == []
