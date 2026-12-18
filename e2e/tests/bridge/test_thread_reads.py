"""The conversation thread read doors over a real bridge conversation.

Two turns on one routed pair leave a thread behind; the operator reads it back through
``GET /api/conversations/{route}/threads`` and
``GET /api/conversations/{route}/transcript?thread_id=``. The transcript must carry both
halves of each exchange — the visitor's ``inbound_text`` and the echo tool's ``answer`` — in
the direction ``?order=`` asks for, with the paging window the doors advertise. The thread
id rides the QUERY because an api-door id carries a percent-encoded principal that no path
spelling round-trips.

The paging/order and refusal arms are driven over twilio deliberately: the read doors are
the SKELETON's, so they lean on the most-proven inbound path rather than on any one channel
plugin. The thread listing and the transcript are the route's readers': its owner reads the
whole records, a principal the route is shared with the caller projection, and an
administrator who neither owns nor is shared the route the route's own 404. The channel arm
proves a scoped non-admin key of the route's owner reads both, and a stranger reads the
transcript once the route is shared with it.

The api door composes its thread id out of the authenticated caller's principal, percent-
encoded with ``safe=''``, and that principal reads its own api thread's transcript beside the
route's readers, so the id has to round-trip through the query: a producer/consumer drift in
the encoding would land as the door's 404. The api arm therefore drives a principal that
genuinely needs encoding, asserts the caller reads their own records back, and that a
principal outside the route reads them not.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from urllib.parse import quote

import pytest

from tai42_e2e.keys import create_service_owner, mint_key_for
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT
from tai42_e2e.principals import create_principal
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.settings import HarnessSettings

from ._bridge_support import ECHO_START, ECHO_TOOL, TWILIO_INBOUND_PATH, BridgeHarness, post_inbound, transcript_path

# Every route targets the echo tool, whose answer is the message.
pytestmark = pytest.mark.needs("kind:identity", "probe-tools", "setting:conversations", "setting:seeded-access-control")
MOCK_TWILIO_ONLY = pytest.mark.skipif(
    HarnessSettings().is_real("twilio"),
    reason="FakeTwilio inbound is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL",
)

# An https callback URL with nothing behind it. Every api-door turn here finishes inside its
# sync wait, which suppresses the callback, so it is never dialled.
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"


async def _channel_route(bridge: BridgeHarness, uniq: Callable[[str], str]) -> tuple[str, str]:
    """A fresh twilio-door route bound to its own runs_as key; returns
    ``(route name, our_identity)``.

    Each spec gets its OWN deployment number: one ``(channel, our_identity)`` pair routes to
    exactly one route, so specs sharing this module-scoped stack must not share a number."""
    route_name = uniq("l13-route").replace("_", "-")
    runs_as = uniq("l13-exec")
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


async def _api_route(bridge: BridgeHarness, uniq: Callable[[str], str]) -> str:
    """A fresh api-door route bound to its own runs_as key; returns the route name.

    The api door composes the thread's address out of the authenticated caller's principal,
    so its thread ids carry a percent-encoded principal the read has to round-trip."""
    route_name = uniq("l13-api").replace("_", "-")
    runs_as = uniq("l13-api-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_api_route(
        route_name=route_name,
        tool=ECHO_TOOL,
        runs_as=runs_as,
        callback_url=_UNREACHABLE_CALLBACK,
        start_expr=ECHO_START,
    )
    return route_name


async def _two_exchanges(bridge: BridgeHarness, uniq: Callable[[str], str], identity: str) -> list[tuple[str, str]]:
    """Route two inbound messages through the bridge on one pair; return the
    ``(inbound text, answer)`` exchanges in the order they were sent."""
    exchanges = [(text, text) for text in (uniq("l13-in1"), uniq("l13-in2"))]
    port = bridge.stack.port_b
    for text, answer in exchanges:
        inbound = bridge.twilio_inbound(our_identity=identity, client=BRIDGE_TWILIO_CLIENT, text=text, port=port)
        response = await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)
        assert response.status_code == 204, response.text
        # Wait for the answer to leave before firing the next, so the transcript order is
        # the send order and not a race between two in-flight turns.
        await wait_one_send(bridge.fake_twilio, answer)
    return exchanges


@MOCK_TWILIO_ONLY
@pytest.mark.needs("kind:channels:twilio", "helper:twilio")
async def test_threads_and_transcript_read_back_a_bridge_conversation(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route_name, identity = await _channel_route(bridge, uniq)
    exchanges = await _two_exchanges(bridge, uniq, identity)

    listing = await bridge.api().get(f"/api/conversations/{route_name}/threads")
    assert listing["total"] == 1
    assert listing["page_size"] == 50
    assert listing["next_cursor"] is None
    (thread,) = listing["items"]
    assert thread["client_address"] == BRIDGE_TWILIO_CLIENT
    assert thread["message_count"] == len(exchanges)
    assert thread["last_activity_at"] > 0
    assert thread["last_delivery_status"]

    thread_id = thread["thread_id"]
    transcript = await bridge.api().get(transcript_path(route_name, thread_id))
    assert transcript["total"] == len(exchanges)
    assert transcript["page_size"] == 50
    assert transcript["next_cursor"] is None
    # Oldest first by default, both halves of each exchange, in the order they were sent —
    # and the answer echoes the direction it was read in.
    assert transcript["order"] == "asc"
    assert [(item["inbound_text"], item["answer"]) for item in transcript["items"]] == exchanges
    assert all(item["thread_id"] == thread_id for item in transcript["items"])

    # ``order=desc`` reads the same thread newest first — the direction a live tail wants,
    # because the first page then always holds the latest messages (the Studio monitor's read).
    newest = await bridge.api().get(transcript_path(route_name, thread_id, order="desc"))
    assert newest["order"] == "desc"
    assert newest["total"] == len(exchanges)
    assert [(item["inbound_text"], item["answer"]) for item in newest["items"]] == exchanges[::-1]
    # The pages run in that direction from ITS own end: the first page of desc is the newest
    # page and never the oldest.
    newest_page = await bridge.api().get(transcript_path(route_name, thread_id, order="desc", page_size=1))
    assert [item["inbound_text"] for item in newest_page["items"]] == [exchanges[-1][0]]
    assert newest_page["next_cursor"] is not None

    # A page that does not exhaust the thread names the cursor of the next one, which reads on
    # from it; a page size above the server cap is capped rather than refused.
    first = await bridge.api().get(transcript_path(route_name, thread_id, page_size=1))
    assert first["total"] == len(exchanges)
    assert first["page_size"] == 1
    assert [item["inbound_text"] for item in first["items"]] == [exchanges[0][0]]
    second = await bridge.api().get(transcript_path(route_name, thread_id, page_size=1, cursor=first["next_cursor"]))
    assert [item["inbound_text"] for item in second["items"]] == [exchanges[1][0]]
    assert second["next_cursor"] is None
    capped = await bridge.api().get(f"/api/conversations/{route_name}/threads?page_size=5000")
    assert capped["page_size"] == 200


@MOCK_TWILIO_ONLY
@pytest.mark.needs("kind:channels:twilio")
async def test_unknown_route_and_thread_are_uniform_404s(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    route_name, _identity = await _channel_route(bridge, uniq)
    missing_route = uniq("l13-nosuch").replace("_", "-")

    await bridge.api().get(f"/api/conversations/{missing_route}/threads", expect=404)
    await bridge.api().get(transcript_path(missing_route, "bridge:nope"), expect=404)
    # A real route, a thread it never held: the same uniform 404, so a probe cannot tell a
    # never-seen thread from one living under another route.
    await bridge.api().get(transcript_path(route_name, "bridge:nope"), expect=404)
    # A malformed window is refused, never a silently clamped read: a page size the query model
    # refuses is a 422, a cursor no page returned the operation's 400.
    await bridge.api().get(f"/api/conversations/{route_name}/threads?page_size=0", expect=422)
    await bridge.api().get(f"/api/conversations/{route_name}/threads?page_size=nine", expect=422)
    await bridge.api().get(f"/api/conversations/{route_name}/threads?cursor=not-a-cursor", expect=400)
    # A query the transcript door's model refuses is a 422 naming the member: no thread id at
    # all, a blank one, and a direction that is neither asc nor desc.
    await bridge.api().get(f"/api/conversations/{route_name}/transcript", expect=422)
    await bridge.api().get(transcript_path(route_name, "   "), expect=422)
    await bridge.api().get(transcript_path(route_name, "bridge:nope", order="sideways"), expect=422)


@MOCK_TWILIO_ONLY
@pytest.mark.needs("kind:channels:twilio", "helper:twilio")
async def test_channel_listing_and_transcript_are_the_route_readers(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route_name, identity = await _channel_route(bridge, uniq)
    await _two_exchanges(bridge, uniq, identity)
    thread_id = (await bridge.api().get(f"/api/conversations/{route_name}/threads"))["items"][0]["thread_id"]

    # A scoped key the root mints is the root's own: it reaches the doors (the route table maps
    # them to e2e-all) but is not an administrator. It acts as the route's owner, so it reads
    # the listing and the transcript, the whole records. An absent thread is the uniform 404.
    scoped = await bridge.mint_key(user_id=uniq("l13-scoped"), scopes=["e2e-all"])
    reader = bridge.api(token=scoped)
    assert (await reader.get(f"/api/conversations/{route_name}/threads", expect=200))["total"] == 1
    real = await reader.get(transcript_path(route_name, thread_id), expect=200)
    assert real["total"] == 2
    assert all("error" in item for item in real["items"])
    # A route-keyed thread aggregates no linked person.
    assert real["person_id"] is None
    absent = await reader.request_raw("GET", transcript_path(route_name, "bridge:nope"))
    assert absent.status_code == 404
    assert absent.json() == {"error": "conversation thread not found: 'bridge:nope'"}, absent.text

    # An administrator of its own, neither owner nor sharee, reads the route's own 404; once
    # the owner shares the route with it, it reads the transcript as the caller projection.
    stranger_id = await create_service_owner(bridge.api(), uniq, role="admin")
    _stranger_key, stranger_token = await mint_key_for(bridge.api(), uniq, stranger_id, scopes=["e2e-all"])
    stranger = bridge.api(token=stranger_token)
    refused = await stranger.request_raw("GET", transcript_path(route_name, thread_id))
    assert refused.status_code == 404
    assert refused.json() == {"error": f"route {route_name} is not yours or does not exist"}, refused.text
    await bridge.api().post(f"/api/conversations/{route_name}/share", json={"with": [stranger_id]})
    shared = await stranger.get(transcript_path(route_name, thread_id), expect=200)
    assert shared["total"] == 2
    assert all("error" not in item for item in shared["items"])


async def test_api_door_caller_reads_their_own_transcript(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    """The principal an api-door thread's name holds reads it back through the transcript door.

    An api-door thread id ends in ``{principal percent-encoded with safe=''}/{end-user id}``,
    so the turn that WRITES the address and the read that fetches it must spell the encoding
    the same way; a drift would land as the door's 404. This caller's key acts as a principal
    whose id carries the ``:`` an OIDC subject does, so the thread is only readable if the two
    spellings agree on percent-encoding."""
    route_name = await _api_route(bridge, uniq)
    principal = f"oidc:google:{uniq('l13-owner')}"
    encoded = quote(principal, safe="")
    assert encoded != principal, "this leg only bites while the principal needs percent-encoding"
    await create_principal(bridge.api(), uniq, kind="service", role="admin", user_id=principal)
    _caller_key, caller_token = await mint_key_for(bridge.api(), uniq, principal, scopes=["e2e-all"])
    caller = bridge.api(token=caller_token)
    end_user = uniq("l13-enduser")

    exchanges = [(text, text) for text in (uniq("l13-api-in1"), uniq("l13-api-in2"))]
    threads = set()
    for text, answer in exchanges:
        # A sync wait carries the answer inline, so the turn is finished — and the record
        # written — by the time the door answers; no polling stands between the two turns.
        accepted = await caller.post(
            f"/api/conversations/{route_name}/messages",
            json={"external_user_id": end_user, "text": text, "wait_seconds": 20},
            expect=200,
        )
        assert accepted["answer"]["status"] == "answered"
        assert accepted["answer"]["answer"] == answer
        threads.add(accepted["thread_id"])
    # Both turns of one (caller, end user) pair belong to ONE thread, and its id names the
    # caller's principal in the encoded form the read has to reproduce.
    (thread_id,) = threads
    assert thread_id.endswith(f":{encoded}/{end_user}")

    # The proof: the principal the thread's name holds reads it back, neither owning nor shared the route.
    transcript = await caller.get(transcript_path(route_name, thread_id))
    assert transcript["total"] == len(exchanges)
    assert [(item["inbound_text"], item["answer"]) for item in transcript["items"]] == exchanges
    assert all(item["thread_id"] == thread_id for item in transcript["items"])
    # Served as the CALLER projection, the read of a principal that does not own the route:
    # every record names this principal and withholds the route key's run detail.
    assert all(item["caller_principal"] == principal for item in transcript["items"])
    assert all("error" not in item for item in transcript["items"])

    # Another principal, neither owner, sharee nor the thread's own, reads the route's own 404.
    stranger_id = await create_service_owner(bridge.api(), uniq, role="admin")
    _stranger_key, stranger_token = await mint_key_for(bridge.api(), uniq, stranger_id, scopes=["e2e-all"])
    await bridge.api(token=stranger_token).get(transcript_path(route_name, thread_id), expect=404)
    # The thread LISTING is the route's readers': the caller neither owns the route nor is
    # shared it, so it gets the route's own not-found.
    await caller.get(f"/api/conversations/{route_name}/threads", expect=404)
    (listed,) = (await bridge.api().get(f"/api/conversations/{route_name}/threads"))["items"]
    assert listed["thread_id"] == thread_id
    assert listed["client_address"] == f"{encoded}/{end_user}"
    assert listed["message_count"] == len(exchanges)
