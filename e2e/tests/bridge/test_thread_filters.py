"""The thread-listing filters and the message text search over a real bridge
conversation.

Two turns on one routed pair leave a thread behind; the operator narrows the listing with
``?status=``/``?address=``, narrows a transcript with ``?q=``, and searches the whole route
with ``GET /api/conversations/{route}/messages/search?q=``. Each filter is a bounded
post-scan, so every envelope carries a ``truncated`` flag; on this small conversation it is
always ``false``, proving the flag is published and off, never a silent cut.

Driven over twilio: the filters are the SKELETON's, so they lean on the most-proven inbound
path rather than any one channel plugin.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from urllib.parse import urlencode

import pytest

from tai42_e2e.channel_doors import TWILIO_INBOUND_PATH, post_inbound
from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT
from tai42_e2e.recorded_sends import wait_one_send

from ._bridge_support import BridgeHarness, route_thread_id, transcript_path, wait_record_status

# The route targets the echo tool, whose answer is the message.
pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "probe-tools",
        "helper:twilio",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.leg("mock", "twilio"),
]


async def _channel_route(bridge: BridgeHarness, uniq: Callable[[str], str]) -> tuple[str, str]:
    route_name = uniq("l14-route").replace("_", "-")
    runs_as = uniq("l14-exec")
    identity = f"+1555{secrets.randbelow(10**7):07d}"
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=ECHO_TOOL,
        runs_as=runs_as,
        channel="twilio",
        our_identity=identity,
        start_expr=ECHO_START,
    )
    return route_name, identity


async def _two_exchanges(bridge: BridgeHarness, uniq: Callable[[str], str], identity: str) -> list[tuple[str, str]]:
    exchanges = [(text, text) for text in (uniq("l14-in1"), uniq("l14-in2"))]
    port = bridge.stack.port_b
    for text, answer in exchanges:
        inbound = bridge.twilio_inbound(our_identity=identity, client=BRIDGE_TWILIO_CLIENT, text=text, port=port)
        assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)).status_code == 204
        await wait_one_send(bridge.fake_twilio, answer)
    return exchanges


# The full delivery-status vocabulary the door validates against — the same enum the store
# indexes by. A value outside it is a loud 400.
_DELIVERY_STATUSES = ("accepted", "pending_delivery", "provisional", "delivered", "failed", "shed", "silent")


async def test_thread_filters_narrow_the_listing_and_the_search(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route_name, identity = await _channel_route(bridge, uniq)
    exchanges = await _two_exchanges(bridge, uniq, identity)

    # The vendor holds a send before its record leaves ``pending_delivery``: the status is read once every
    # record is ``delivered``, which is terminal.
    thread_id = await route_thread_id(bridge, route_name, BRIDGE_TWILIO_CLIENT)
    records = (await bridge.api().get(transcript_path(route_name, thread_id)))["items"]
    for record in records:
        await wait_record_status(bridge, route_name, record["message_id"], {"delivered"})
    (thread,) = (await bridge.api().get(f"/api/conversations/{route_name}/threads"))["items"]
    status = thread["last_delivery_status"]

    # (a) status filter: the thread's own status matches; a DIFFERENT valid status excludes it.
    # Both envelopes publish ``truncated`` and, on this tiny route, it is off.
    matched = await bridge.api().get(f"/api/conversations/{route_name}/threads?status={status}")
    assert [item["thread_id"] for item in matched["items"]] == [thread_id]
    assert matched["truncated"] is False
    other_status = next(s for s in _DELIVERY_STATUSES if s != status)
    missed = await bridge.api().get(f"/api/conversations/{route_name}/threads?status={other_status}")
    assert missed["items"] == []
    assert missed["truncated"] is False

    # (b) an unknown status is a loud 400 at the edge, never a silently ignored filter.
    await bridge.api().get(f"/api/conversations/{route_name}/threads?status=nope", expect=400)

    # (c) address filter: a substring of the client address keeps the thread; a substring that
    # is nowhere in it excludes it.
    hit = await bridge.api().get(f"/api/conversations/{route_name}/threads?address={BRIDGE_TWILIO_CLIENT[-4:]}")
    assert [item["thread_id"] for item in hit["items"]] == [thread_id]
    miss = await bridge.api().get(f"/api/conversations/{route_name}/threads?address=zzz-nowhere")
    assert miss["items"] == []

    # (d) transcript ``q``: a word from the FIRST inbound keeps only that record; a word in no
    # record is an empty page (never a 404, because the thread itself exists).
    needle = exchanges[0][0]
    filtered = await bridge.api().get(transcript_path(route_name, thread_id, q=needle))
    assert [item["inbound_text"] for item in filtered["items"]] == [exchanges[0][0]]
    assert filtered["truncated"] is False
    empty = await bridge.api().get(transcript_path(route_name, thread_id, q="zzz-nowhere"))
    assert empty["items"] == []

    # (e) the route-scoped message search spans the thread's records; a matching word finds the
    # record whichever thread it lives on, and the envelope carries ``truncated``.
    found = await bridge.api().get(f"/api/conversations/{route_name}/messages/search?{urlencode({'q': needle})}")
    assert needle in [item["inbound_text"] for item in found["items"]]
    assert found["truncated"] is False
    # The search's ``q`` is required: a bare call is a 422 naming it.
    await bridge.api().get(f"/api/conversations/{route_name}/messages/search", expect=422)
