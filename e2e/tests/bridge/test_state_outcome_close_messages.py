"""A state update held for the reply's outcome, read by the next message on the same thread.

A twilio TOOL route's binding declares an update ``on: "outcome"``: it names the ``mark`` program of
a template attached to the state, so the turn's write is held until the turn's reply reaches its
first announced delivery status and is then applied with that status. The binding's injection reads
the mark into the next turn's payload.

The fake vendor holds the send of reply 1 open while message 2 arrives. Message 2's turn waits for
the held write, so it reads the record WITH turn 1's mark once the send lands. A send held past the
states drain bound fails that turn with the route's error text, and the held save is listed as
``awaiting_outcome`` on the pending-saves door.

A turn whose tool parks on an ask lands with its reply pending: its held mark is listed ``parked``
and holds up nothing, so the next message on the thread runs at once. The answer's resumed reply
re-arms the mark and applies it with that reply's status.

A reply whose status a later turn reads gets no automatic receipt: the test posts its ``delivered`` once the
record stands ``provisional``, so ``provisional`` is the first status it announces.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tai42_e2e.manifests import (
    BRIDGE_STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS,
    BRIDGE_TWILIO_CLIENT,
    BRIDGE_TWILIO_FROM,
    BRIDGE_TWILIO_FROM_B,
)
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.state_records import declare_state
from tai42_e2e.waiting import wait_absent_async, wait_for_async

from ._bridge_support import TWILIO_INBOUND_PATH, TWILIO_STATUS_PATH, BridgeHarness, answer_record, post_inbound

pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "probe-tools",
        "helper:twilio",
        "setting:conversations",
        "setting:router:states",
        "setting:seeded-access-control",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio"),
        reason="FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL",
    ),
]

_ECHO_TOOL = "e2e_echo"
_HOLD_AND_PARK_TOOL = "e2e_tool_target_hold_and_park"


def _injection(field: str) -> dict[str, Any]:
    """Prefix the tool's ``field`` argument with the record's mark ("none" before any)."""
    return {"jq": {"content": rf'"\(.m.note // "none")|\($input.{field})"'}, "into": field}


# The ``mark`` program writes ``<label>:<status>``; ``status`` is handed in when the reply lands.
# The longest the stub holds a send: past the drain bound, below the channel's own send timeout.
_HOLD_CEILING_SECONDS = 25.0
_MARK_JQ = '[{op: "set", path: ["note"], value: ($input.label + ":" + $input.status)}]'


async def _declare_mark(bridge: BridgeHarness, uniq: Callable[[str], str]) -> tuple[str, str]:
    """Declare a thread state with a template attached at ``m`` serving the ``mark`` program; ``(state, template)``."""
    api = bridge.api()
    state = uniq("outcome_mark")
    template = uniq("outcome-tpl").replace("_", "-")
    # A state declares one property of its own; the mark lives under the template attached at ``m``.
    await declare_state(api, state, "thread", {"topic": {"type": "string"}})
    await api.put(
        f"/api/state-templates/{template}",
        json={
            "document": {
                "kind": "state-template",
                "name": template,
                "schema": {"type": "object", "properties": {"note": {"type": "string"}}},
                "template_jq": {
                    "mark": {
                        "purpose": "update",
                        "params": ["label", "status"],
                        "writes": [["note"]],
                        "jq": {"content": _MARK_JQ},
                    }
                },
            }
        },
    )
    await api.put(f"/api/states/{state}/attachments/{template}", json={"path": ["m"], "parameters": {}})
    return state, template


async def _route(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    identity: str,
    *,
    tool: str,
    start_expr: str,
    state_binding: dict[str, Any],
    reply_expr: str | None = None,
    reply_texts: dict[str, str] | None = None,
) -> str:
    """A twilio route on ``identity`` serving ``tool`` under ``state_binding``; return its name."""
    runs_as = uniq("om-runs-as")
    route_name = uniq("om-route").replace("_", "-")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=tool,
        runs_as=runs_as,
        channel="twilio",
        our_identity=identity,
        start_expr=start_expr,
        reply_expr=reply_expr,
        reply_texts=reply_texts,
    )
    await bridge.set_target_config(target_kind="tool", target_name=tool, state_binding=state_binding)
    return route_name


async def _bound_route(
    bridge: BridgeHarness, uniq: Callable[[str], str], identity: str, reply_texts: dict[str, str] | None = None
) -> tuple[str, str]:
    """Bind a twilio tool route on ``identity`` that holds a ``mark`` for the reply's outcome; ``(state, route)``."""
    state, template = await _declare_mark(bridge, uniq)
    update = {"template_jq": f"{template}.mark", "adapter": {"content": '{label: "asked"}'}, "on": "outcome"}
    binding = {"states": [{"state": state, "input_injections": [_injection("payload")], "updates": [update]}]}
    route = await _route(
        bridge,
        uniq,
        identity,
        tool=_ECHO_TOOL,
        start_expr="{payload: .message}",
        state_binding=binding,
        reply_texts=reply_texts,
    )
    return state, route


async def _parking_route(bridge: BridgeHarness, uniq: Callable[[str], str], identity: str) -> tuple[str, str]:
    """Bind a twilio route on ``identity`` whose tool holds a ``mark`` for the reply, then parks; ``(state, route)``.

    Each turn's question is the message prefixed with the mark it read; the answer is the reply.
    """
    state, template = await _declare_mark(bridge, uniq)
    binding = {"states": [{"state": state, "input_injections": [_injection("marker")]}]}
    start = f"{{marker: .message, state: {json.dumps(state)}, program: {json.dumps(template + '.mark')}}}"
    route = await _route(
        bridge,
        uniq,
        identity,
        tool=_HOLD_AND_PARK_TOOL,
        start_expr=start,
        state_binding=binding,
        reply_expr=".result.answer",
    )
    return state, route


def _hold_bodies_with(bridge: BridgeHarness, needle: str, released: threading.Event) -> Callable[[], Awaitable[None]]:
    """A send barrier that holds every send whose body carries ``needle`` until ``released`` is set.

    The barrier runs in the stub's own thread and loop, so the flag is a thread-safe event it polls.
    """

    async def is_released() -> bool:
        return released.is_set()

    async def barrier() -> None:
        if needle in bridge.fake_twilio.messages[-1]["body"]:
            await wait_for_async(
                is_released, deadline=_HOLD_CEILING_SECONDS, message="the held send was never released"
            )

    return barrier


async def _sends_matching(bridge: BridgeHarness, text: str) -> list[dict[str, object]]:
    return bridge.fake_twilio.sends_matching(text)


async def _deliver_once_provisional(bridge: BridgeHarness, route_name: str, text: str) -> None:
    """Post ``delivered`` for the withheld reply carrying ``text`` once its record stands ``provisional``.

    The receipt also releases the thread's next send, which holds for this reply's delivery.
    """
    send = await wait_one_send(bridge.fake_twilio, text, deadline=20.0)

    async def provisional() -> dict[str, Any] | None:
        record = await answer_record(bridge, route_name, text)
        return record if record is not None and record["delivery_status"] == "provisional" else None

    await wait_for_async(provisional, deadline=20.0, message=f"the reply carrying {text!r} never stood provisional")
    port = bridge.stack.port_b
    status = bridge.twilio_status(message_sid=send["sid"], status="delivered", port=port)
    assert (await post_inbound(bridge.stack, TWILIO_STATUS_PATH, status, port=port)).status_code == 204


async def _text(bridge: BridgeHarness, identity: str, text: str, client: str = BRIDGE_TWILIO_CLIENT) -> None:
    port = bridge.stack.port_b
    inbound = bridge.twilio_inbound(our_identity=identity, client=client, text=text, port=port)
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)).status_code == 204


async def test_the_next_message_waits_for_the_held_reply_and_reads_its_mark(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    _, route = await _bound_route(bridge, uniq, BRIDGE_TWILIO_FROM)
    first, second = uniq("om-first"), uniq("om-second")
    released = threading.Event()
    bridge.fake_twilio.receipts.withhold(first)
    bridge.fake_twilio.send_barrier = _hold_bodies_with(bridge, first, released)
    try:
        await _text(bridge, BRIDGE_TWILIO_FROM, first)
        await wait_one_send(bridge.fake_twilio, f"none|{first}")
        await _text(bridge, BRIDGE_TWILIO_FROM, second)
        await wait_absent_async(
            lambda: _sends_matching(bridge, second), window=2.0, message="message 2 was answered while reply 1 was held"
        )
        released.set()
        await _deliver_once_provisional(bridge, route, f"none|{first}")
        reply = await wait_one_send(bridge.fake_twilio, second, deadline=30.0)
    finally:
        released.set()
        bridge.fake_twilio.send_barrier = None
    assert reply["body"] == f"asked:provisional|{second}"


async def test_a_reply_held_past_the_drain_bound_fails_the_next_turn_naming_the_held_save(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    error_text = uniq("om-error")
    state, _ = await _bound_route(bridge, uniq, BRIDGE_TWILIO_FROM_B, reply_texts={"error": error_text})
    first, second = uniq("om-held"), uniq("om-after")
    released = threading.Event()
    bridge.fake_twilio.send_barrier = _hold_bodies_with(bridge, first, released)
    try:
        await _text(bridge, BRIDGE_TWILIO_FROM_B, first)
        await wait_one_send(bridge.fake_twilio, f"none|{first}")
        await _text(bridge, BRIDGE_TWILIO_FROM_B, second)
        await wait_one_send(bridge.fake_twilio, error_text, deadline=BRIDGE_STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS + 20.0)
        assert bridge.fake_twilio.sends_matching(second) == []
        page = await bridge.api().get("/api/state-pending-saves?status=awaiting_outcome")
        held = [item for item in page["items"] if state in item["states"]]
        assert [item["status"] for item in held] == ["awaiting_outcome"], page
    finally:
        released.set()
        bridge.fake_twilio.send_barrier = None


def _fresh_number() -> str:
    return f"+1650{uuid.uuid4().int % 10**7:07d}"


async def _held_statuses(bridge: BridgeHarness, state: str) -> list[str]:
    """The statuses of the outstanding saves that write ``state``, newest first."""
    page = await bridge.api().get("/api/state-pending-saves")
    return [item["status"] for item in page["items"] if state in item["states"]]


async def _answer_park(bridge: BridgeHarness, marker: str, answer: str) -> None:
    """Answer the ask the turn of ``marker`` parked on."""
    (park,) = await wait_decoded_records(bridge.stack, f"tool_target_park:{marker}", deadline=20.0)
    await bridge.api().post(f"/api/interactions/{park['interaction_id']}/answer", json={"answer": answer})


@pytest.mark.needs("kind:interactions")
async def test_a_parked_turn_holds_up_no_message_and_its_resumed_reply_applies_the_mark(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    identity, client = _fresh_number(), _fresh_number()
    state, route = await _parking_route(bridge, uniq, identity)
    first, second, third = uniq("op-first"), uniq("op-second"), uniq("op-third")
    answer_1, answer_2 = uniq("op-answer-1"), uniq("op-answer-2")
    bridge.fake_twilio.receipts.withhold(answer_1)
    bridge.fake_twilio.receipts.withhold(answer_2)

    await _text(bridge, identity, first, client)
    await wait_decoded_records(bridge.stack, f"tool_target_park:none|{first}", deadline=20.0)

    async def parked() -> list[str] | None:
        statuses = await _held_statuses(bridge, state)
        return statuses if statuses == ["parked"] else None

    await wait_for_async(parked, deadline=20.0, message="the parked turn's mark was never listed parked")

    # The next message on the thread runs at once: the parked mark holds nothing up.
    await _text(bridge, identity, second, client)
    await wait_decoded_records(
        bridge.stack, f"tool_target_park:none|{second}", deadline=BRIDGE_STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS / 2
    )

    await _answer_park(bridge, f"none|{first}", answer_1)
    await _deliver_once_provisional(bridge, route, answer_1)
    await _answer_park(bridge, f"none|{second}", answer_2)
    await _deliver_once_provisional(bridge, route, answer_2)

    async def settled() -> bool | None:
        return True if await _held_statuses(bridge, state) == [] else None

    await wait_for_async(settled, deadline=20.0, message="a resumed reply's mark was never applied")

    # Each resumed reply applied its mark with the status its send landed with.
    await _text(bridge, identity, third, client)
    await wait_decoded_records(bridge.stack, f"tool_target_park:asked:provisional|{third}", deadline=20.0)
