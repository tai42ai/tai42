"""The first-contact greeting: delivered once as its own message, and its ``{pairing_code}`` is live.

A greeting-configured target. The FIRST admitted inbound from an address is answered with the configured greeting as
a send of its own, beside the turn's answer: on a tool target the answer is the next send of the same record, whose
whole ``answer`` text joins both (greeting + blank line + answer), so a transcript reader reads the turn as one
answer; on a template's route the inbound's own record answers with the greeting alone and the session's reply is a
record of its own. A SECOND inbound from that address carries no greeting — first contact is the person-row
creation, and the row now exists. When the template references ``{pairing_code}``, a fresh code is minted at
greeting time and rendered into the greeting message; that code is a real, live pair code — redeeming it from another
channel links the two (a greeting code can chain another channel).
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlencode

import pytest

from tai42_e2e.manifests import (
    BRIDGE_TWILIO_CLIENT,
    BRIDGE_TWILIO_CLIENT_B,
    BRIDGE_TWILIO_FROM,
    BRIDGE_TWILIO_FROM_B,
    BRIDGE_WHATSAPP_CLIENT,
    BRIDGE_WHATSAPP_PHONE_ID,
)
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.settings import HarnessSettings

from ._bridge_support import (
    LINKED_TEXT,
    TWILIO_INBOUND_PATH,
    WHATSAPP_INBOUND_PATH,
    BridgeHarness,
    extract_pair_code,
    post_inbound,
    wait_send_to,
)

pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "mutable",
        "helper:twilio",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio") or HarnessSettings().is_real("whatsapp"),
        reason="the channel stubs are the 'twilio'/'whatsapp' mock leg; the real legs run under TAI_E2E_REAL",
    ),
]


@pytest.mark.needs("kind:channels:whatsapp", "helper:whatsapp", "setting:agent-kind:e2e-fake-kind")
async def test_greeting_leads_once_and_its_pairing_code_is_redeemable(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    port = bridge.stack.port_b

    exec_tw = uniq("l18-exec-tw")
    exec_wa = uniq("l18-exec-wa")
    agent = await bridge.session_target(exec_tw)
    await bridge.mint_key(user_id=exec_wa, scopes=["e2e-all"])
    greet = uniq("l18-greet")
    # A template that references {pairing_code}: a fresh code is minted at greeting time and
    # rendered in. The greeting text itself carries a per-test marker so it is identifiable.
    await bridge.set_target_config(
        target_kind="agent", target_name=agent, multichannel=True, greeting_template=f"{greet} {{pairing_code}}"
    )
    route_tw = uniq("l18-route-tw").replace("_", "-")
    route_wa = uniq("l18-route-wa").replace("_", "-")
    await bridge.create_channel_route(
        route_name=route_tw, agent=agent, runs_as=exec_tw, channel="twilio", our_identity=BRIDGE_TWILIO_FROM
    )
    await bridge.create_channel_route(
        route_name=route_wa,
        agent=agent,
        runs_as=exec_wa,
        channel="whatsapp",
        our_identity=BRIDGE_WHATSAPP_PHONE_ID,
    )

    answer1 = uniq("l18-ans1")
    answer2 = uniq("l18-ans2")

    # First inbound: the greeting is a send of its own, exactly ``{greet} {code}``, and the session's reply another.
    first = bridge.twilio_inbound(our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, text=answer1, port=port)
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, first, port=port)).status_code == 204
    (greeting_send,) = await wait_send_to(
        bridge.fake_twilio, to=BRIDGE_TWILIO_CLIENT, needle=greet, deadline=SESSION_DEADLINE
    )
    code = extract_pair_code(greeting_send["body"])
    assert greeting_send["body"] == f"{greet} {code}", greeting_send["body"]
    (answer_send,) = await wait_send_to(
        bridge.fake_twilio, to=BRIDGE_TWILIO_CLIENT, needle=answer1, deadline=SESSION_DEADLINE
    )
    assert answer_send["body"] == f"echo: {answer1}", answer_send["body"]

    # The inbound's own record answers with the greeting alone; the session's reply is not joined into it.
    thread_id = (await bridge.api().get(f"/api/conversations/{route_tw}/threads"))["items"][0]["thread_id"]
    transcript = await bridge.api().get(
        f"/api/conversations/{route_tw}/transcript?{urlencode({'thread_id': thread_id})}"
    )
    assert f"{greet} {code}" in [item["answer"] for item in transcript["items"]], transcript["items"]

    # Second inbound from the SAME address: no greeting, no code — just the session's reply.
    second = bridge.twilio_inbound(
        our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, text=answer2, port=port
    )
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, second, port=port)).status_code == 204
    await wait_send_to(bridge.fake_twilio, to=BRIDGE_TWILIO_CLIENT, needle=answer2, deadline=SESSION_DEADLINE)
    sends = await wait_send_to(bridge.fake_twilio, to=BRIDGE_TWILIO_CLIENT, count=3)
    # The greeting was delivered EXACTLY ONCE across both turns — the once-only invariant.
    assert sum(1 for send in sends if send["body"].startswith(f"{greet} ")) == 1, [s["body"] for s in sends]

    # The greeting's minted code is a real, live pair code: redeeming it from whatsapp links
    # the two conversations. The whatsapp side is itself a first contact, so it ALSO fires its
    # greeting — delivered here as its own leading message (with a fresh code of its own that
    # could chain a third channel), FOLLOWED by the ``linked`` reply as the next send.
    redeem = bridge.whatsapp_inbound(phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=BRIDGE_WHATSAPP_CLIENT, text=code)
    assert (await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, redeem, port=port)).status_code == 200
    wa_greeting, wa_linked = await wait_send_to(bridge.fake_whatsapp, to=BRIDGE_WHATSAPP_CLIENT, count=2)
    assert wa_greeting["body"].startswith(f"{greet} "), wa_greeting["body"]
    # The whatsapp greeting minted its OWN fresh code, not the redeemed one.
    assert extract_pair_code(wa_greeting["body"]) != code, wa_greeting["body"]
    assert wa_linked["body"] == LINKED_TEXT, wa_linked["body"]


@pytest.mark.needs("probe-tools")
async def test_greeting_leads_once_on_a_tool_target(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    """The greeting path is target-agnostic: a greeting-configured TOOL target delivers the
    greeting as its OWN leading message on first contact, then the tool reply as the next
    send, and the address's second message carries no greeting. The template is a fixed string
    (no ``{pairing_code}``), so the first send is exactly ``{greet}`` and the second the bare
    tool reply; the record still stores both joined as ``{greet}\\n\\n{tool reply}``."""
    port = bridge.stack.port_b

    greet = uniq("l18-tool-greet")
    await bridge.set_target_config(
        target_kind="tool", target_name="e2e_echo", multichannel=True, greeting_template=greet
    )
    exec_key = uniq("l18-tool-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    route = uniq("l18-tool-route").replace("_", "-")
    # A distinct deployment number from the agent leg's: one ``(channel, our_identity)`` pair
    # routes to exactly one route, and the two tests share this module's stack.
    await bridge.create_tool_channel_route(
        route_name=route,
        tool="e2e_echo",
        runs_as=exec_key,
        channel="twilio",
        our_identity=BRIDGE_TWILIO_FROM_B,
        start_expr="{payload: .message}",
    )

    # First contact: the greeting leads as its own send, then the tool echo as the next send.
    first = uniq("l18-tool-msg1")
    inbound1 = bridge.twilio_inbound(
        our_identity=BRIDGE_TWILIO_FROM_B, client=BRIDGE_TWILIO_CLIENT_B, text=first, port=port
    )
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound1, port=port)).status_code == 204
    greeting_send, answer_send = await wait_send_to(bridge.fake_twilio, to=BRIDGE_TWILIO_CLIENT_B, count=2)
    assert greeting_send["body"] == greet, greeting_send["body"]
    assert answer_send["body"] == first, answer_send["body"]

    # The record still carries both joined as its whole answer text (greeting, blank line,
    # then the tool reply) — the transcript reads the turn as one answer.
    thread_id = (await bridge.api().get(f"/api/conversations/{route}/threads"))["items"][0]["thread_id"]
    transcript = await bridge.api().get(f"/api/conversations/{route}/transcript?{urlencode({'thread_id': thread_id})}")
    assert transcript["items"][0]["answer"] == f"{greet}\n\n{first}", transcript["items"][0]

    # Second message from the SAME address: no greeting — just the tool reply, one send.
    second = uniq("l18-tool-msg2")
    inbound2 = bridge.twilio_inbound(
        our_identity=BRIDGE_TWILIO_FROM_B, client=BRIDGE_TWILIO_CLIENT_B, text=second, port=port
    )
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound2, port=port)).status_code == 204
    sends = await wait_send_to(bridge.fake_twilio, to=BRIDGE_TWILIO_CLIENT_B, count=3)
    assert sends[2]["body"] == second, sends[2]["body"]
    # The greeting was delivered EXACTLY ONCE across both turns — the once-only invariant.
    assert sum(1 for send in sends if send["body"] == greet) == 1, [s["body"] for s in sends]
