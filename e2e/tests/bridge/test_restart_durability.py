"""Restart durability + replay idempotency.

* A provider webhook replayed under the same message id starts NO second turn (the door's
  replay dedupe), while a genuinely new message on the same pair does.
* A record whose delivery already reached a terminal state survives a real serve-worker
  restart untouched: the boot re-drive respects it and never re-delivers it (exactly-once
  across a restart).
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.waiting import wait_for_async

from ._bridge_support import (
    TWILIO_INBOUND_PATH,
    BridgeHarness,
    default_twilio_identity,
    post_inbound,
)

# FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL, not in CI.
pytestmark = [
    pytest.mark.needs(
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

# An https callback URL with no server behind it — the delivery POST connection-refuses, so
# the record exhausts its (shortened) attempts and lands terminal ``failed``.
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"


@pytest.mark.needs("kind:channels:twilio", "helper:twilio")
async def test_provider_replay_starts_no_second_turn(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    identity = default_twilio_identity()
    client = BRIDGE_TWILIO_CLIENT
    exec_key = uniq("l8-exec")
    agent = await bridge.session_target(exec_key)
    route_name = uniq("l8-route").replace("_", "-")
    await bridge.create_channel_route(
        route_name=route_name, agent=agent, runs_as=exec_key, channel="twilio", our_identity=identity
    )
    port = bridge.stack.port_b

    answer1 = uniq("l8-a1")
    answer2 = uniq("l8-a2")

    # Fire 1 — one turn, one send.
    inbound = bridge.twilio_inbound(our_identity=identity, client=client, text=f"first {answer1}", port=port)
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)).status_code == 204
    await wait_one_send(bridge.fake_twilio, answer1)

    # Replay the IDENTICAL webhook (same MessageSid) — the door dedupes it before any accept,
    # so no second turn runs and no second answer is sent.
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)).status_code == 204

    # A genuinely new message on the same pair (a fresh MessageSid) DOES start a turn. The
    # session answers its inputs in order, so once the fresh one is answered a replayed turn
    # would have answered first: the first answer went out once.
    fresh = bridge.twilio_inbound(our_identity=identity, client=client, text=f"second {answer2}", port=port)
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, fresh, port=port)).status_code == 204
    await wait_one_send(bridge.fake_twilio, answer2)
    assert len(bridge.fake_twilio.sends_matching(answer1)) == 1


@pytest.mark.needs("mutable", "process", "setting:CONVERSATIONS_DELIVERY_MAX_ATTEMPTS=2", "topology:replicas")
async def test_terminal_record_survives_a_serve_restart_and_is_not_re_driven(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    exec_key = uniq("l8r-exec")
    agent = await bridge.session_target(exec_key)
    route_name = uniq("l8r-route").replace("_", "-")
    await bridge.create_api_route(
        route_name=route_name, agent=agent, runs_as=exec_key, callback_url=_UNREACHABLE_CALLBACK
    )

    answer = uniq("l8r")
    caller_token = await bridge.mint_key(user_id=uniq("l8r-caller"), scopes=["e2e-all"])
    await bridge.api(token=caller_token).post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("l8r-user"), "text": f"async {answer}"},
        expect=202,
    )

    # The session's reply goes to the unreachable callback, which exhausts the shortened attempt
    # ladder → terminal failed. It is a record of its own: the message's intake record carries no answer.
    async def reply_failed() -> dict | None:
        failed = (await bridge.list_failed())["items"]
        for item in failed:
            if item["route_name"] == route_name:
                record = await bridge.get_record(route_name, item["message_id"])
                if answer in (record["answer"] or ""):
                    return record
        return None

    record = await wait_for_async(reply_failed, deadline=30.0, message=f"the reply on {route_name!r} never failed")
    message_id = record["message_id"]
    attempts_before = record["attempts"]

    # Restart the serve worker that ran the turn; its boot re-drive re-reads the record store.
    bridge.stack.restart("serve-b")

    # The terminal record survived the restart and the re-drive left it exactly as it was —
    # a terminal record is never re-delivered, so its attempt count did not move.
    after = await bridge.get_record(route_name, message_id)
    assert after["delivery_status"] == "failed"
    assert after["answer_status"] == "answered"
    assert after["attempts"] == attempts_before
