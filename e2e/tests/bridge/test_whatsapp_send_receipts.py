"""What Meta's word on a message does: which status settles it, and what waits for it.

``sent`` says Meta took the message and settles nothing; ``read`` says the person has it, with no ``delivered``
before it. Either counts on a number that is no longer in use. The messages of one notification or question leave one
at a time: a message Meta reports failed stops those after it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.connections import connection_view
from tai42_e2e.echo_routes import echo_route
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.manifests import BRIDGE_WHATSAPP_PHONE_ID
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.tool_calls import call_as, refusal_text
from tai42_e2e_waiting import wait_for_async

from ._bridge_support import (
    BridgeHarness,
    answer_record,
    new_whatsapp_number,
    post_whatsapp,
    post_whatsapp_text,
    wait_record_status,
)

pytestmark = [
    pytest.mark.needs(
        "kind:channels:whatsapp",
        "kind:identity",
        "helper:whatsapp",
        "setting:conversations",
        "setting:seeded-access-control",
        "topology:replicas",
    ),
    pytest.mark.leg("mock", "whatsapp"),
]


async def _report(bridge: BridgeHarness, send: dict[str, Any], status: str) -> None:
    """Have Meta report ``send`` as ``status``; the door answers once it is recorded."""
    await post_whatsapp(
        bridge.stack,
        bridge.whatsapp_status(phone_number_id=send["phone_number_id"], wamid=send["wamid"], status=status),
    )


@pytest.mark.needs("probe-tools")
async def test_sent_settles_nothing_and_read_settles_the_message_of_a_number_out_of_use(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    api, text = bridge.api(), uniq("receipts")
    number, fields = await new_whatsapp_number(api, uniq, waba_id=fresh_digits(15))
    bridge.fake_whatsapp.receipts.withhold(text)
    async with echo_route(api, uniq, channel="whatsapp", connection_id=number) as route:
        await post_whatsapp_text(
            bridge,
            text,
            phone_number_id=fields["phone_number_id"],
            wa_id=fresh_digits(13),
            port=bridge.stack.port_b,
        )
        send = await wait_one_send(bridge.fake_whatsapp, text)
        answered = await wait_for_async(
            lambda: answer_record(bridge, route, text), deadline=15.0, message="the answer was never recorded"
        )
        await wait_record_status(bridge, route, answered["message_id"], {"provisional"})

        async def settled() -> tuple[str, dict[str, str]]:
            record = await answer_record(bridge, route, text)
            assert record is not None
            return record["delivery_status"], record["receipts"]

        await _report(bridge, send, "sent")
        assert await settled() == ("provisional", {})

        disabled = bridge.fake_whatsapp.build_account_update(
            app_secret=bridge.whatsapp_secret,
            waba_id=fields["waba_id"],
            value={"event": "DISABLED_UPDATE", "ban_info": {"waba_ban_state": "DISABLE"}},
        )
        await post_whatsapp(bridge.stack, disabled)
        assert (await connection_view(api, number))["state"] == "error"
        await _report(bridge, send, "read")
        assert await settled() == ("delivered", {send["wamid"]: "delivered"})


@pytest.mark.needs("kind:interactions", "setting:tool:ask", "setting:tool:notify_user")
@pytest.mark.usefixtures("bridge_default_accounts")
@pytest.mark.parametrize(("tool", "words"), [("notify_user", "message"), ("ask", "question")])
async def test_a_message_reported_failed_stops_the_ones_after_it(
    tool: str, words: str, bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    marker, person = uniq("in-order"), fresh_digits(13)
    bridge.fake_whatsapp.receipts.withhold(marker)
    pictures = [
        {"kind": "image", "url": f"https://files.example.com/{marker}-{name}.jpg", "caption": f"{marker} {name}"}
        for name in ("first", "second")
    ]
    sending = asyncio.create_task(
        call_as(
            bridge.stack,
            bridge.root_token,
            tool,
            {words: marker, "channel": "whatsapp", "recipient": person, "media": pictures},
            port=bridge.stack.port_a,
        )
    )
    try:
        first = await wait_one_send(bridge.fake_whatsapp, marker)
        assert (first["phone_number_id"], first["to"]) == (BRIDGE_WHATSAPP_PHONE_ID, person)
        await _report(bridge, first, "failed")
        refused = await asyncio.wait_for(sending, timeout=15.0)
    finally:
        await cancel_and_wait(sending)

    stopped = f"channel 'whatsapp' reported outbound '{first['wamid']}' FAILED before the next message was sent"
    assert stopped in refusal_text(refused)
    assert bridge.fake_whatsapp.sends_matching(marker) == [first]
