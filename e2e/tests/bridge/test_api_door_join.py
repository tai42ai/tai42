"""An api-door conversation joins a person, and the api caller reads the merged thread.

The echo tool's target reachable on a channel route (twilio) and an api route, each turn's answer
its message's text. The person mints a code on the channel side and submits it through the API
DOOR — a plain authed ``POST`` whose caller principal is the api conversation's identity
(api-door conversations can join persons). The redeem answers ``linked``.

Two switch-points are pinned at the door. The redeem response's ``thread_id`` is the api
leg's OLD route-keyed thread — the key is fixed at accept, BEFORE the merge lands, so this
turn still belongs to the pre-link thread. The very NEXT api message keys the aggregated
``bridge:@person:{id}`` thread instead. Then, after a post-merge message on each leg, the
SAME api caller, neither owner nor sharee of either route, polls its post-merge record: the
record's address names the caller, whichever thread it keys. One of the person's addresses on the
api route names the caller too, so under that route it reads the person thread's records
addressed to it, and nothing of the channel leg. Once both routes are shared with the caller it
is a reader of both and is served BOTH legs' records — the full merged history.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import quote

import pytest

from tai42_e2e.channel_doors import TWILIO_INBOUND_PATH, post_inbound
from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL
from tai42_e2e.keys import create_service_owner, mint_key_for
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT, BRIDGE_TWILIO_FROM
from tai42_e2e.recorded_sends import wait_one_send

from ._bridge_support import LINKED_TEXT, BridgeHarness, extract_pair_code, transcript_path, wait_send_to

pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "mutable",
        "probe-tools",
        "helper:twilio",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.leg("mock", "twilio"),
]

# The bridge thread namespaces: a route-keyed thread is ``bridge:{route}:{address}``; a
# linked person's aggregated thread is ``bridge:@person:{person_id}``.
_BRIDGE_PREFIX = "bridge:"
_PERSON_PREFIX = "bridge:@person:"
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"


async def test_api_caller_joins_a_person_and_reads_the_merged_thread(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    port = bridge.stack.port_b
    await bridge.set_target_config(target_kind="tool", target_name=ECHO_TOOL, multichannel=True)

    # The channel leg: a twilio route that mints a code with /link.
    exec_ch = uniq("l19-exec-ch")
    await bridge.mint_key(user_id=exec_ch, scopes=["e2e-all"])
    route_ch = uniq("l19-route-ch").replace("_", "-")
    await bridge.create_tool_channel_route(
        route_name=route_ch,
        tool=ECHO_TOOL,
        runs_as=exec_ch,
        channel="twilio",
        our_identity=BRIDGE_TWILIO_FROM,
        start_expr=ECHO_START,
    )
    # The api leg: an api route, plus the caller key whose principal IS the api conversation's
    # identity (the turn runs as the route's runs_as key, not the caller).
    exec_api = uniq("l19-exec-api")
    await bridge.mint_key(user_id=exec_api, scopes=["e2e-all"])
    route_api = uniq("l19-route-api").replace("_", "-")
    await bridge.create_tool_api_route(
        route_name=route_api,
        tool=ECHO_TOOL,
        runs_as=exec_api,
        callback_url=_UNREACHABLE_CALLBACK,
        start_expr=ECHO_START,
    )
    principal = await create_service_owner(bridge.api(), uniq, role="admin")
    _caller_key, caller_token = await mint_key_for(bridge.api(), uniq, principal, scopes=["e2e-all"])
    caller = bridge.api(token=caller_token)
    end_user = uniq("l19-user")
    old_key = f"{_BRIDGE_PREFIX}{route_api}:{quote(principal, safe='')}/{end_user}"

    # Mint the code on the channel side.
    link_inbound = bridge.twilio_inbound(
        our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, text="/link", port=port
    )
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, link_inbound, port=port)).status_code == 204
    (link_reply,) = await wait_send_to(bridge.fake_twilio, to=BRIDGE_TWILIO_CLIENT, needle="Your pairing code is ")
    code = extract_pair_code(link_reply["body"])

    # Submit the code through the api door. It answers ``linked`` — and its thread_id is the
    # api leg's OLD route key, because the key is fixed at accept, before the merge lands.
    redeem = await caller.post(
        f"/api/conversations/{route_api}/messages",
        json={"external_user_id": end_user, "text": code, "wait_seconds": 20},
        expect=200,
    )
    assert redeem["answer"]["status"] == "answered"
    assert redeem["answer"]["answer"] == LINKED_TEXT
    assert redeem["thread_id"] == old_key, redeem["thread_id"]

    # The two post-merge messages, one per leg, both key the aggregated person thread now.
    api_text = uniq("l19-api-in")
    ch_text = uniq("l19-ch-in")

    # Post-merge on the api leg: its thread_id is now the person key, and its answer is the
    # target's turn (not a pairing reply).
    api_msg = await caller.post(
        f"/api/conversations/{route_api}/messages",
        json={"external_user_id": end_user, "text": api_text, "wait_seconds": 20},
        expect=200,
    )
    assert api_msg["answer"]["answer"] == api_text
    assert api_msg["thread_id"].startswith(_PERSON_PREFIX), api_msg["thread_id"]
    person_thread = api_msg["thread_id"]
    assert person_thread != old_key

    # Post-merge on the channel leg.
    ch_inbound = bridge.twilio_inbound(
        our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, text=ch_text, port=port
    )
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, ch_inbound, port=port)).status_code == 204
    await wait_one_send(bridge.fake_twilio, ch_text)

    # The api caller, neither owner nor sharee of the routes, polls its post-merge record by
    # id: the record's address names it. It reads the caller projection.
    polled = await bridge.get_record(route_api, api_msg["message_id"], token=caller_token)
    assert polled["thread_id"] == person_thread
    assert polled["answer"] == api_text
    assert "attempts" not in polled

    # An address of the person on the api route names the same caller: it reads the person
    # thread's record addressed to it, as the caller projection, and not the channel leg's.
    own = await caller.get(transcript_path(route_api, person_thread))
    assert own["total"] == 1, own
    (own_record,) = own["items"]
    assert own_record["inbound_text"] == api_text
    assert own_record["caller_principal"] == principal
    assert "attempts" not in own_record
    assert own["person_id"] == person_thread.removeprefix(_PERSON_PREFIX)
    assert own["person_addresses"] == []

    # Shared both routes, it is served BOTH legs' post-merge records — the merged history,
    # aggregated across the person's routes.
    for route_name in (route_api, route_ch):
        await bridge.api().post(f"/api/conversations/{route_name}/share", json={"with": [principal]})
    transcript = await caller.get(transcript_path(route_api, person_thread))
    assert transcript["total"] == 2, transcript
    by_text = {item["inbound_text"]: item for item in transcript["items"]}
    assert set(by_text) == {api_text, ch_text}, set(by_text)
    # The aggregate genuinely spans BOTH doors: the api leg's record names this caller
    # principal, the channel leg's names none — one merged history across the two routes.
    assert by_text[api_text]["caller_principal"] == principal
    assert by_text[ch_text]["caller_principal"] is None
    assert by_text[api_text]["answer"] == api_text
    assert by_text[ch_text]["answer"] == ch_text
