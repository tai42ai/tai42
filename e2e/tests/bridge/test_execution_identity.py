"""Execution identity on the bridge path.

The turn runs AS the route's runs_as key, authorized live at fire against that key's
current grants:

* Automatic revocation: a bound key that runs, then is de-scoped (deleted), makes the next
  fire refused with the client-safe ``unavailable`` line, not a crash.
* A route's runs_as names only a key of the route's owner; a key the owner does not hold is
  refused at create.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_skeleton.authz.execution import RUNS_AS_NOT_HELD

from tai42_e2e.keys import create_service_owner, mint_key_for
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT, BRIDGE_TWILIO_FROM_B
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.route_reply_texts import UNAVAILABLE_TEXT
from tai42_e2e.session_driving import template
from tai42_e2e.settings import HarnessSettings

from ._bridge_support import TWILIO_INBOUND_PATH, BridgeHarness, default_twilio_identity, post_inbound

# FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL, not in CI.
pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "setting:agent-kind:e2e-fake-kind",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio"),
        reason="FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL",
    ),
]


async def _fire(bridge: BridgeHarness, identity: str, client: str, text: str) -> None:
    port = bridge.stack.port_b
    inbound = bridge.twilio_inbound(our_identity=identity, client=client, text=text, port=port)
    resp = await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)
    assert resp.status_code == 204, resp.text


@pytest.mark.needs("helper:twilio")
async def test_headline_automatic_revocation(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    identity = default_twilio_identity()
    client = BRIDGE_TWILIO_CLIENT
    route_name = uniq("l4-route").replace("_", "-")
    runs_as = uniq("l4-exec")
    agent = await bridge.session_target(runs_as)
    await bridge.create_channel_route(
        route_name=route_name,
        agent=agent,
        runs_as=runs_as,
        channel="twilio",
        our_identity=identity,
    )

    # A fire under the live, authorized key reaches the session, which answers.
    answer = uniq("l4-ok")
    await _fire(bridge, identity, client, f"answered {answer}")
    await wait_one_send(bridge.fake_twilio, answer)

    # Revoke the runs_as key by deleting it — no route-side step.
    await bridge.delete_key(runs_as)

    # The next fire is refused at the key's bind, before the session: the client-safe
    # ``unavailable`` line answers it, and the text never reaches the session to be answered back.
    bridge.fake_twilio.reset()
    after = uniq("l4-after")
    await _fire(bridge, identity, client, f"after revocation {after}")
    send = await wait_one_send(bridge.fake_twilio, UNAVAILABLE_TEXT)
    assert send["from"] == identity
    assert send["to"] == client
    assert bridge.fake_twilio.sends_matching(after) == []


async def test_bind_a_key_you_do_not_own_is_rejected(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    # An owner other than the root's principal, acting through a key of its own.
    root = bridge.api()
    owner = await create_service_owner(root, uniq)
    _owner_key, owner_token = await mint_key_for(root, uniq, owner)
    agent = await template(bridge.api(token=owner_token), uniq)

    # A key the owner does NOT hold: the root mints it, so it is the root's principal's.
    foreign_key = uniq("l4-foreign")
    await bridge.mint_key(user_id=foreign_key, scopes=["e2e-all"])

    # Binding a key the owner does not hold is refused at create, naming the runs_as member.
    # A second identity (not the headline leg's) so the runs_as rule is what refuses it,
    # never the already-routed-identity guard the shared stack would raise first.
    refused = await bridge.create_channel_route(
        route_name=uniq("l4-badroute").replace("_", "-"),
        agent=agent,
        runs_as=foreign_key,
        channel="twilio",
        our_identity=BRIDGE_TWILIO_FROM_B,
        token=owner_token,
        expect=400,
    )
    assert refused == {"error": RUNS_AS_NOT_HELD, "field": "runs_as"}, refused
