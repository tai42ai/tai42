"""API-caller round-trip.

The authed ``POST /api/conversations/{route}/messages`` door: the sync-wait carrying the
answer inline in a ``200`` (callback suppressed), a caller that hangs up during the sync
wait whose finished answer is NOT claimed inline but delivered by the route's callback, the
async ``202`` whose permanently undeliverable callback lands ``failed`` on the route owner's
failed listing, and the read door's readers (the invoking caller reads its own record as the
caller-safe projection, which withholds the route key's internal detail; the route's owner
reads that detail; another principal reads nothing).

Each route targets a tool, whose turn's answer the door carries: the echo tool, or the sleep
tool where the turn must outlast the caller.

The signed-callback SUCCESS delivery is not exercised here: the contract forces an absolute
HTTPS ``callback_url`` with no insecure opt-out, so a plain-loopback receiver cannot stand in
without TLS. The sync-inline path and the failure path cover the door's outcomes without one.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlencode

import pytest

from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL
from tai42_e2e.keys import create_service_owner, mint_key_for
from tai42_e2e.waiting import wait_for_async

from ._bridge_support import BridgeHarness, wait_record_status

pytestmark = pytest.mark.needs("kind:identity", "probe-tools", "setting:conversations", "setting:seeded-access-control")

# An https callback URL with no server behind it — the delivery POST connection-refuses, so
# the record exhausts its (shortened) attempts and lands terminal ``failed``.
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"


async def _api_route(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    *,
    callback_url: str,
    tool: str = ECHO_TOOL,
    start_expr: str = ECHO_START,
) -> str:
    route_name = uniq("l3-route").replace("_", "-")
    runs_as = uniq("l3-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_api_route(
        route_name=route_name, tool=tool, runs_as=runs_as, callback_url=callback_url, start_expr=start_expr
    )
    return route_name


async def test_sync_wait_returns_answer_inline(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    route_name = await _api_route(bridge, uniq, callback_url=_UNREACHABLE_CALLBACK)
    answer = uniq("l3-sync")

    caller_token = await bridge.mint_key(user_id=uniq("l3-caller"), scopes=["e2e-all"])
    # A fast turn finishing inside the wait answers 200 with the answer inline; the callback
    # is suppressed (mark_wait_delivered) so it never double-fires.
    data = await bridge.api(token=caller_token).post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("l3-user"), "text": f"sync {answer}", "wait_seconds": 20},
        expect=200,
    )
    assert data["answer"]["status"] == "answered"
    assert answer in data["answer"]["answer"]
    # The record settled delivered without a callback POST (the unreachable URL was never hit).
    record = await bridge.get_record(route_name, data["message_id"])
    assert record["delivery_status"] == "delivered"


@pytest.mark.needs("setting:CONVERSATIONS_DELIVERY_MAX_ATTEMPTS=2")
async def test_gone_client_sync_wait_falls_to_the_callback(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    # A caller that hangs up during the sync wait must NOT have its answer claimed inline: the
    # turn finishes inside the window, but the disconnect probe reads gone, so the answer is
    # delivered by the route's callback instead of written to the closed socket. The callback URL
    # is unreachable, so the record exhausts its attempts and lands terminal ``failed`` — proof
    # the callback FIRED (a wrongly claimed inline answer would land ``delivered`` with no
    # callback attempt, and never appear on the failed-delivery list).
    # The turn sleeps well past the hang-up: the client holds the connection open long enough for
    # the server to accept and record the message and start the turn, then closes before the
    # answer is ready, so the claim-time disconnect probe reads gone and the answer falls to the
    # callback.
    route_name = await _api_route(
        bridge, uniq, callback_url=_UNREACHABLE_CALLBACK, tool="e2e_sleep", start_expr="{seconds: 3}"
    )

    caller_token = await bridge.mint_key(user_id=uniq("l3-caller"), scopes=["e2e-all"])
    text = uniq("l3-gone-text")
    bridge.api(token=caller_token).post_and_disconnect(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("l3-user"), "text": text, "wait_seconds": 20},
        hold_seconds=1.0,
    )

    # Find the accepted record by its unique inbound text (the hung-up post read no message_id back).
    async def _find_message_id() -> str | None:
        hits = await bridge.api().get(f"/api/conversations/{route_name}/messages/search?{urlencode({'q': text})}")
        return next((item["message_id"] for item in hits["items"] if item["inbound_text"] == text), None)

    message_id = await wait_for_async(
        _find_message_id, deadline=20.0, message="the gone-client record never appeared on the route"
    )
    # The callback to the unreachable URL exhausts the shortened attempt ladder → failed.
    record = await wait_record_status(bridge, route_name, message_id, {"failed"}, deadline=20.0)
    assert record["answer_status"] == "answered"
    failed = await bridge.list_failed()
    assert any(item["message_id"] == message_id for item in failed["items"])


@pytest.mark.needs("setting:CONVERSATIONS_DELIVERY_MAX_ATTEMPTS=2")
async def test_async_callback_permanent_failure_marks_failed(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    route_name = await _api_route(bridge, uniq, callback_url=_UNREACHABLE_CALLBACK)

    caller_token = await bridge.mint_key(user_id=uniq("l3-caller"), scopes=["e2e-all"])
    accepted = await bridge.api(token=caller_token).post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("l3-user"), "text": "hello"},
        expect=202,
    )
    message_id = accepted["message_id"]

    # The callback to the unreachable URL exhausts the shortened attempt ladder → failed.
    record = await wait_record_status(bridge, route_name, message_id, {"failed"}, deadline=20.0)
    assert record["answer_status"] == "answered"

    # The route owner's failed-delivery listing surfaces it.
    failed = await bridge.list_failed()
    assert any(item["message_id"] == message_id for item in failed["items"])


async def test_read_door_scoping(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    route_name = await _api_route(bridge, uniq, callback_url=_UNREACHABLE_CALLBACK)

    caller_one_id = await create_service_owner(bridge.api(), uniq, role="admin")
    _caller_one_key, caller_one = await mint_key_for(bridge.api(), uniq, caller_one_id, scopes=["e2e-all"])
    caller_two_id = await create_service_owner(bridge.api(), uniq, role="admin")
    _caller_two_key, caller_two = await mint_key_for(bridge.api(), uniq, caller_two_id, scopes=["e2e-all"])

    data = await bridge.api(token=caller_one).post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("l3-user"), "text": "hello", "wait_seconds": 20},
        expect=200,
    )
    message_id = data["message_id"]

    # The invoking integration reads its own record (the caller-safe projection).
    own = await bridge.api(token=caller_one).get(f"/api/conversations/{route_name}/messages/{message_id}")
    assert own["caller_principal"] == caller_one_id
    assert "error" not in own  # the caller projection withholds the route-key run's detail

    # A SECOND integration, neither the route's owner, its sharee nor the record thread's own
    # principal, reads the route's own not-found, an administrator though it is.
    other = await bridge.api(token=caller_two).request_raw(
        "GET", f"/api/conversations/{route_name}/messages/{message_id}"
    )
    assert other.status_code == 404
    assert other.json() == {"error": f"route {route_name} is not yours or does not exist"}, other.text

    # The route's owner (root) reads the whole record including the internal bookkeeping.
    owner_view = await bridge.get_record(route_name, message_id)
    assert owner_view["caller_principal"] == caller_one_id
    assert "error" in owner_view
