"""Whatsapp leg (the second provider).

Meta's GET verification handshake; a signed POST inbound routed to a turn whose answer sends
FROM the correct ``phone_number_id``; a bad signature is 401 with no turn; two
``phone_number_id``s under one credential fire two routes; and an ask round-trip over
whatsapp (deliver → correlated reply → answer returns) — the coverage every sibling
channel has.

The rich-messaging legs extend that spine: a select ask renders natively — interactive
reply buttons for a few short options, an interactive list for more, the numbered-text
fallback past those caps — and a tap answers by the question-bound id; a tap with no
pending question (or a stale id) is a non-answer that bridges the reply title without
disturbing a live ask; ``notify_user`` carries media (image parts) and a template send;
and the split recipient policy admits a freeform send to any recipient while fencing a
template to the allowlist or a known contact.

A shape no Flow control checks (``format: email``) stops the person inside the form: each leg
fires the published Flow's own Footer or control action against the data endpoint, which
refuses a bad value on the submit and on its own step only, runs a declared field reaction
without judging shapes, and completes the form on good values.

The Flow encryption provisioning door registers the public half of the stack's business key
for the default or a named sending number, and refuses a caller with no key (401) or a
non-admin key (403) before any Graph call.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import pytest
import redis as redis_lib

from tai42_e2e import wait_absent_async
from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import (
    BRIDGE_TWILIO_CLIENT,
    BRIDGE_WHATSAPP_CLIENT,
    BRIDGE_WHATSAPP_PHONE_ID,
    BRIDGE_WHATSAPP_PHONE_ID_B,
    BRIDGE_WHATSAPP_PHONE_ID_C,
)
from tai42_e2e.recording_proxy import TargetServer
from tai42_e2e.settings import HarnessSettings

from ._bridge_support import (
    ERROR_ANSWER_TEXT,
    WHATSAPP_INBOUND_PATH,
    BridgeHarness,
    cancel_and_join,
    flow_components_of_type,
    post_inbound,
    request_mentions,
    script_reply,
    tool_text,
    wait_channel_send_count,
    wait_probe_record,
    wait_whatsapp_send,
    whatsapp_flow_action_request,
    whatsapp_get_verify,
)

# The scripted-LLM + FakeWhatsApp round-trips (verify handshake, correlated reply, ask/select)
# are the mock leg for BOTH the 'whatsapp' channel seam and the 'llm' seam (build_bridge_stack
# wires the LLM env too, so TAI_E2E_REAL=llm also sends the bridge LLM to the live provider).
# Either selection real breaks the stub scripting, so the module steps aside; the real legs run
# under TAI_E2E_REAL, not in CI. Inert in the default mock run — both
# is_real checks are False, so collection is byte-for-byte today's.
pytestmark = [
    pytest.mark.needs("kind:identity"),
    pytest.mark.skipif(
        HarnessSettings().is_real("whatsapp") or HarnessSettings().is_real("llm"),
        reason="FakeWhatsApp + scripted-LLM is the 'whatsapp'/'llm' mock leg; real legs under TAI_E2E_REAL",
    ),
]


# The smallest form answer schema: a text field, an integer field, a date field, and an
# ``inputMode: email`` string field, all required — the integer is what the Flow returns as a
# string and the coercion turns back into an int; the ``format: date`` field renders Meta's date
# picker and returns a ``YYYY-MM-DD`` string the decode leaves unchanged; ``contact`` declares the
# email keyboard, so its Flow ``TextInput`` carries Meta's ``input-type: email`` while the value
# still arrives as the typed string.
_FORM_SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string"},
        "amount": {"type": "integer"},
        "when": {"type": "string", "format": "date"},
        "contact": {"type": "string", "inputMode": "email"},
    },
    "required": ["label", "amount", "when", "contact"],
}


# A schema carrying the four new form controls, all on one page so the range pair merges:
# ``colour`` a chips string enum (2..20 choices) → a ChipsSelector; ``size`` a chips string enum
# of ONE choice (below Meta's 2-choice floor) → the documented degrade to the default control (a
# RadioButtonsGroup); ``notes`` a ``textarea`` string with a drawn ``maxLength`` → a TextArea
# carrying ``max-length``; ``start``/``end`` a ``rangeStart`` date pair with a span → ONE
# range-mode CalendarPicker. The page carries a caller ``button_label`` (the footer's text).
_CONTROLS_SCHEMA = {
    "type": "object",
    "properties": {
        "colour": {"type": "string", "enum": ["red", "green", "blue"], "control": "chips"},
        "size": {"type": "string", "enum": ["one"], "control": "chips"},
        "notes": {"type": "string", "control": "textarea", "maxLength": 600},
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 2, "maxDays": 5},
    },
}
_CONTROLS_PAGES = [
    {
        "title": "Details",
        "elements": [
            {"kind": "field", "name": "colour"},
            {"kind": "field", "name": "size"},
            {"kind": "field", "name": "notes"},
            {"kind": "field", "name": "start"},
            {"kind": "field", "name": "end"},
        ],
        "button_label": "Send it",
    }
]

# A ``rangeStart`` date pair the WhatsApp renderer must NOT merge into one range control, because
# a SIBLING field's ``visibleWhen`` names the pair's END — merging would leave that sibling's
# ``${form.end}`` reference reading the one range control's object value. The pair draws as two
# separate single-mode CalendarPickers instead (the documented degrade), so its span is checked
# by the data endpoint and the form publishes endpoint-driven.
_RANGE_WITH_DEPENDENT_SIBLING_SCHEMA = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 1, "maxDays": 30},
        "detail": {"type": "string", "visibleWhen": {"field": "end", "equals": "2026-02-04"}},
    },
}


_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REFERENCE_RE = re.compile(r"\$\{(?:data|form|screen)\.([^}]+)\}")


def _flow_control_names(flow_json: dict) -> list[str]:
    """Every field component's ``name`` across the Flow's screens (the identifier-safe
    wire names — the completed form is echoed back keyed by the fields' labels instead)."""
    return [
        child["name"]
        for screen in flow_json["screens"]
        for child in screen["layout"]["children"]
        if child.get("type") in {"TextInput", "Dropdown", "OptIn", "CalendarPicker"}
    ]


def _text_input_by_name(flow_json: dict, name: str) -> dict:
    """The single ``TextInput`` component carrying ``name`` across the Flow's screens."""
    matches = [
        child
        for screen in flow_json["screens"]
        for child in screen["layout"]["children"]
        if child.get("type") == "TextInput" and child.get("name") == name
    ]
    assert len(matches) == 1, f"expected exactly one TextInput named {name!r}, saw {len(matches)}"
    return matches[0]


def _component_by_name(flow_json: dict, ctype: str, name: str) -> dict:
    """The single ``ctype`` component carrying ``name`` across the Flow's screens."""
    matches = [c for c in flow_components_of_type(flow_json, ctype) if c.get("name") == name]
    assert len(matches) == 1, f"expected exactly one {ctype} named {name!r}, saw {len(matches)}"
    return matches[0]


def _terminal_footer_label(flow_json: dict) -> str:
    """The ``label`` of the terminal screen's Footer (the form's submit button)."""
    footers = flow_components_of_type(flow_json, "Footer")
    assert footers, "the published Flow carries no Footer"
    return footers[-1]["label"]


def _assert_flow_wire_names_identifier_safe(flow_json: dict) -> None:
    """Every component ``name``, screen-``data`` key, navigate-``payload`` key and
    ``${data.…}`` / ``${form.…}`` reference the created Flow carries is in Meta's
    identifier grammar. Field labels and the terminal ``complete`` action's payload keys
    (the human-readable completion labels) are not wire names and may carry any character."""
    for reference in _REFERENCE_RE.findall(json.dumps(flow_json)):
        assert _IDENTIFIER_RE.fullmatch(reference), reference
    for name in _flow_control_names(flow_json):
        assert _IDENTIFIER_RE.fullmatch(name), name
    for screen in flow_json["screens"]:
        for data_key in screen.get("data", {}):
            assert _IDENTIFIER_RE.fullmatch(data_key), data_key
        for child in screen["layout"]["children"]:
            action = child.get("on-click-action")
            if isinstance(action, dict) and action.get("name") == "navigate":
                for payload_key in action.get("payload", {}):
                    assert _IDENTIFIER_RE.fullmatch(payload_key), payload_key


def _fresh_wa_id() -> str:
    """A distinct human wa_id per leg, so no two asks contend for the single
    pending-question slot on one ``(phone_number_id, wa_id)`` pair."""
    return f"1650{uuid.uuid4().int % 10**9:09d}"


def _fresh_phone_id() -> str:
    """A distinct sending ``phone_number_id`` per leg (a route's ``our_identity``)."""
    return f"9{uuid.uuid4().int % 10**14:014d}"


@pytest.mark.needs("kind:channels:whatsapp", "setting:seeded-access-control")
async def test_verify_handshake(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    challenge = uniq("challenge")
    good = bridge.fake_whatsapp.verify_params(verify_token=bridge.whatsapp_verify_token, challenge=challenge)
    resp = await whatsapp_get_verify(bridge.stack, good)
    assert resp.status_code == 200
    assert resp.text == challenge

    # A wrong verify token is refused — the challenge is never echoed.
    bad = bridge.fake_whatsapp.verify_params(verify_token="wrong-token", challenge=challenge)
    bad_resp = await whatsapp_get_verify(bridge.stack, bad)
    assert bad_resp.status_code == 403


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:llm",
    "helper:whatsapp",
    "setting:agent",
    "setting:conversations",
    "setting:seeded-access-control",
)
async def test_signed_inbound_runs_turn_and_bad_signature_is_denied(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    exec_key = uniq("l7-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    route_name = uniq("l7-route").replace("_", "-")
    # Its own phone_number_id so it never collides with the two-ids leg on the shared stack.
    identity = BRIDGE_WHATSAPP_PHONE_ID_C
    await bridge.create_channel_route(
        route_name=route_name,
        agent="tools_agent",
        execution_key=exec_key,
        channel="whatsapp",
        our_identity=identity,
    )
    port = bridge.stack.port_b

    # A bad signature is 401 and starts no turn.
    bad = bridge.whatsapp_inbound(phone_number_id=identity, wa_id=BRIDGE_WHATSAPP_CLIENT, text="ignored", valid=False)
    bad_resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, bad, port=port)
    assert bad_resp.status_code == 401
    assert bridge.llm_stub.requests == []

    # A genuinely-signed inbound runs the turn; the answer sends FROM the routed phone_number_id.
    answer = uniq("l7-ans")
    script_reply(bridge.llm_stub, f"wa {answer}")
    good = bridge.whatsapp_inbound(phone_number_id=identity, wa_id=BRIDGE_WHATSAPP_CLIENT, text="hello whatsapp")
    good_resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, good, port=port)
    assert good_resp.status_code == 200
    send = await wait_whatsapp_send(bridge.fake_whatsapp, answer)
    assert send["phone_number_id"] == identity
    assert send["to"] == BRIDGE_WHATSAPP_CLIENT


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:llm",
    "helper:whatsapp",
    "setting:agent",
    "setting:conversations",
    "setting:seeded-access-control",
)
async def test_two_phone_number_ids_two_agents(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    exec_a = uniq("l7-exec-a")
    exec_b = uniq("l7-exec-b")
    await bridge.mint_key(user_id=exec_a, scopes=["e2e-all"])
    await bridge.mint_key(user_id=exec_b, scopes=["e2e-all"])
    await bridge.create_channel_route(
        route_name=uniq("l7-route-a").replace("_", "-"),
        agent="tools_agent",
        execution_key=exec_a,
        channel="whatsapp",
        our_identity=BRIDGE_WHATSAPP_PHONE_ID,
    )
    await bridge.create_channel_route(
        route_name=uniq("l7-route-b").replace("_", "-"),
        agent="tools_agent",
        execution_key=exec_b,
        channel="whatsapp",
        our_identity=BRIDGE_WHATSAPP_PHONE_ID_B,
    )
    port = bridge.stack.port_b

    answer_a = uniq("l7-two-a")
    answer_b = uniq("l7-two-b")
    script_reply(bridge.llm_stub, f"pid-a {answer_a}", f"pid-b {answer_b}")

    inbound_a = bridge.whatsapp_inbound(
        phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=BRIDGE_WHATSAPP_CLIENT, text="to pid A"
    )
    assert (await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, inbound_a, port=port)).status_code == 200
    send_a = await wait_whatsapp_send(bridge.fake_whatsapp, answer_a)
    assert send_a["phone_number_id"] == BRIDGE_WHATSAPP_PHONE_ID

    inbound_b = bridge.whatsapp_inbound(
        phone_number_id=BRIDGE_WHATSAPP_PHONE_ID_B, wa_id=BRIDGE_WHATSAPP_CLIENT, text="to pid B"
    )
    assert (await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, inbound_b, port=port)).status_code == 200
    send_b = await wait_whatsapp_send(bridge.fake_whatsapp, answer_b)
    assert send_b["phone_number_id"] == BRIDGE_WHATSAPP_PHONE_ID_B


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_ask_round_trip_over_whatsapp(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    question = uniq("l7-ask-q")
    ask_answer = uniq("l7-ask-a")

    async def ask() -> object:
        # ask over whatsapp delivers FROM the default phone_number_id to the
        # allowlisted wa_id and stores a Tier-2 pending correlation on that pair.
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask", {"question": question, "channel": "whatsapp", "recipient": BRIDGE_WHATSAPP_CLIENT}
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        await wait_whatsapp_send(bridge.fake_whatsapp, question)
        # The signed reply on the same pair correlates and forwards to the callback door.
        reply = bridge.whatsapp_inbound(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=BRIDGE_WHATSAPP_CLIENT, text=ask_answer
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == ask_answer


async def _ask_select(bridge: BridgeHarness, *, question: str, recipient: str, options: list[str]) -> asyncio.Task:
    """Open a select ask over whatsapp (delivered FROM the default phone_number_id) and
    return the still-running task; the caller drives the reply and awaits the answer."""

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": recipient,
                    "answer_format": "select",
                    "options": options,
                },
            )
        return result.data.answer

    return asyncio.create_task(ask())


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_select_renders_buttons_and_tap_answers_option_text(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-buttons-q")
    options = ["Retry", "Replace", "Cancel"]  # <= 3 short unique options -> reply buttons
    wa_id = _fresh_wa_id()

    ask_task = await _ask_select(bridge, question=question, recipient=wa_id, options=options)
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        # Rendered as an interactive reply-buttons message, one button per option.
        assert send["type"] == "interactive"
        interactive = send["payload"]["interactive"]
        assert interactive["type"] == "button"
        buttons = interactive["action"]["buttons"]
        assert [b["reply"]["title"] for b in buttons] == options
        # The chosen button carries the question-bound id {interaction_id}:{index}.
        chosen = buttons[1]["reply"]
        assert chosen["id"].endswith(":1")
        reply = bridge.whatsapp_interactive_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            reply_kind="button_reply",
            reply_id=chosen["id"],
            title=chosen["title"],
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    # The tap answers with the exact option text bound to that button's index.
    assert resolved == options[1]


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_select_renders_list_and_pick_answers_option_text(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-list-q")
    # > 3 options (past the button cap) but <= 10 short rows -> interactive list.
    options = ["North", "South", "East", "West", "Central"]
    wa_id = _fresh_wa_id()

    ask_task = await _ask_select(bridge, question=question, recipient=wa_id, options=options)
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        assert send["type"] == "interactive"
        interactive = send["payload"]["interactive"]
        assert interactive["type"] == "list"
        rows = interactive["action"]["sections"][0]["rows"]
        assert [r["title"] for r in rows] == options
        chosen = rows[3]
        assert chosen["id"].endswith(":3")
        reply = bridge.whatsapp_interactive_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            reply_kind="list_reply",
            reply_id=chosen["id"],
            title=chosen["title"],
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == options[3]


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_over_cap_select_falls_back_to_numbered_text_answered_by_typed_reply(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-fallback-q")
    # 11 options exceeds the list-row cap -> the numbered-text fallback (today's shape).
    options = [f"Choice {index}" for index in range(1, 12)]
    wa_id = _fresh_wa_id()

    ask_task = await _ask_select(bridge, question=question, recipient=wa_id, options=options)
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        assert send["type"] == "text"
        assert "Reply with the text of one option." in send["body"]
        # The human types an option verbatim; the correlated text reply answers the ask.
        reply = bridge.whatsapp_inbound(phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=wa_id, text=options[4])
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == options[4]


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:llm",
    "helper:whatsapp",
    "setting:agent",
    "setting:conversations",
    "setting:seeded-access-control",
)
async def test_button_reply_without_pending_bridges_the_title(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    exec_key = uniq("l7-btn-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    identity = _fresh_phone_id()
    await bridge.create_channel_route(
        route_name=uniq("l7-btn-route").replace("_", "-"),
        agent="tools_agent",
        execution_key=exec_key,
        channel="whatsapp",
        our_identity=identity,
    )
    answer = uniq("l7-btn-ans")
    script_reply(bridge.llm_stub, f"echoed {answer}")

    # A button tap with NO pending question on this pair is not an answer: the tap's
    # human-readable TITLE routes to the bridge like any unrelated message (the wire id
    # never reaches the agent), and a well-signed tap is never a 5xx.
    title = uniq("l7-btn-title")
    reply = bridge.whatsapp_interactive_reply(
        phone_number_id=identity,
        wa_id=_fresh_wa_id(),
        reply_kind="button_reply",
        reply_id="0000-none:0",
        title=title,
    )
    resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
    assert resp.status_code == 200, resp.text

    send = await wait_whatsapp_send(bridge.fake_whatsapp, answer)
    assert send["phone_number_id"] == identity
    # The bridged turn saw the reply TITLE, not the wire id.
    assert any(request_mentions(bridge.llm_stub, index, title) for index in range(len(bridge.llm_stub.requests)))


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "probe-tools",
    "helper:whatsapp",
    "setting:conversations",
    "setting:seeded-access-control",
    "store:redis",
)
async def test_button_tap_carries_reply_id_onto_the_tool_payload_params(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    """Composed-path proof for the inbound-fidelity lane: a button tap with no pending
    question bridges as a fresh turn whose ROUTED TOOL PAYLOAD carries the tapped wire id
    under ``.params.reply_id`` — the exact seam a channel-agnostic tool consumer reads.

    Driven end to end over the live stack: signed whatsapp webhook → inbound decode →
    ``conversations.accept(params=…)`` → route → tool dispatch → the tool records what it
    received."""
    exec_key = uniq("l7-rid-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    identity = _fresh_phone_id()
    probe = uniq("l7-rid")
    # The tool records the id it actually received under .params; the fallback makes the
    # unfixed behavior (no params) an observably-different value, not a KeyError.
    await bridge.create_tool_channel_route(
        route_name=uniq("l7-rid-route").replace("_", "-"),
        tool="e2e_record",
        execution_key=exec_key,
        channel="whatsapp",
        our_identity=identity,
        start_expr=f'{{key: "{probe}", value: (.params.reply_id // "none")}}',
        reply_expr="null",
    )

    reply_id = "int-shipping:2"
    reply = bridge.whatsapp_interactive_reply(
        phone_number_id=identity,
        wa_id=_fresh_wa_id(),
        reply_kind="button_reply",
        reply_id=reply_id,
        title=uniq("l7-rid-title"),
    )
    resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
    assert resp.status_code == 200, resp.text

    recorded = await wait_probe_record(bridge, probe)
    # The tool saw the tapped wire id under .params.reply_id — not the "none" fallback.
    assert [entry["value"] for entry in recorded] == [reply_id]


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "probe-tools",
    "helper:whatsapp",
    "setting:conversations",
    "setting:seeded-access-control",
    "store:redis",
)
async def test_completed_form_without_a_pending_ask_bridges_its_values_and_flow_token(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    """A completed Flow (``nfm_reply``) whose flow token names no pending ask of the pair —
    the ask was withdrawn, lapsed or already answered — is still the participant's message:
    it bridges as a fresh turn whose ROUTED TOOL PAYLOAD carries the submitted values as the
    readable ``label: value`` text and as ``.form``, and the token under ``.params.flow_token``.

    Driven end to end over the live stack: signed whatsapp webhook → inbound decode →
    ``conversations.accept(text=…, form=…, params=…)`` → route → tool dispatch → the tool records
    what it received."""
    exec_key = uniq("l7-stale-form-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    identity = _fresh_phone_id()
    probe = uniq("l7-stale-form")
    # One string carries the three seams a consumer reads; the fallback makes a turn without
    # params an observably-different value, not a jq error.
    await bridge.create_tool_channel_route(
        route_name=uniq("l7-stale-form-route").replace("_", "-"),
        tool="e2e_record",
        execution_key=exec_key,
        channel="whatsapp",
        our_identity=identity,
        start_expr=(
            f'{{key: "{probe}", value: ((.params.flow_token // "none") + "|" + (.form | tojson) + "|" + .message)}}'
        ),
        reply_expr="null",
    )

    stale_token = uniq("l7-stale-form-token")
    reply = bridge.whatsapp_nfm_reply(
        phone_number_id=identity,
        wa_id=_fresh_wa_id(),
        response={"flow_token": stale_token, "Full name": "Alice", "Count": "7"},
    )
    resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
    assert resp.status_code == 200, resp.text

    recorded = await wait_probe_record(bridge, probe)
    [value] = [entry["value"] for entry in recorded]
    token, form, text = value.split("|", 2)
    assert token == stale_token
    assert json.loads(form) == {"Full name": "Alice", "Count": "7"}
    assert text == "Full name: Alice\nCount: 7"


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:llm",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_stale_button_tap_restores_pending_ask(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    question = uniq("l7-stale-q")
    options = ["Yes", "No"]  # 2 short options -> reply buttons
    wa_id = _fresh_wa_id()
    # If the stale title routes to a turn on the default identity, this reply resolves it.
    script_reply(bridge.llm_stub, uniq("l7-stale-bridge"))

    ask_task = await _ask_select(bridge, question=question, recipient=wa_id, options=options)
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        correct = send["payload"]["interactive"]["action"]["buttons"][1]["reply"]  # bound to "No"
        # A STALE tap (an id whose interaction part is not this ask's) is NOT an answer:
        # the pending question is restored untouched and the tap's title is bridged.
        stale = bridge.whatsapp_interactive_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            reply_kind="button_reply",
            reply_id="0000-gone:0",
            title=uniq("l7-stale-title"),
        )
        stale_resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, stale, port=bridge.stack.port_b)
        assert stale_resp.status_code == 200, stale_resp.text  # non-answer, never a 5xx
        assert not ask_task.done()  # the live ask survived the stale tap

        # The correct bound tap now resolves the SAME still-pending ask.
        good = bridge.whatsapp_interactive_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            reply_kind="button_reply",
            reply_id=correct["id"],
            title=correct["title"],
        )
        good_resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, good, port=bridge.stack.port_b)
        assert good_resp.status_code == 200, good_resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == options[1]


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_form_over_whatsapp_flow_and_nfm_reply_answers_with_a_typed_dict(
    bridge: BridgeHarness, uniq: Callable[[str], str], target_server: TargetServer
) -> None:
    question = uniq("l7-form-q")
    picture_link = f"{target_server.url}/picture.png"
    pictures_fetched = sum(record.path == "/picture.png" for record in target_server.records)
    good_answer = {
        "label": uniq("l7-form-label"),
        "amount": 4,
        "when": "2026-09-27",
        "contact": "alice@example.com",
    }
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": _FORM_SCHEMA,
                    "pages": [
                        {
                            "title": "Form",
                            "elements": [
                                {"kind": "image", "src": picture_link, "alt": "A picture"},
                                {"kind": "field", "name": "label"},
                                {"kind": "field", "name": "amount"},
                                {"kind": "field", "name": "when"},
                                {"kind": "field", "name": "contact"},
                            ],
                        }
                    ],
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        # The form ask is an interactive Flow send; its schema was created + published once
        # (uncached), and the send opens exactly that published flow.
        assert send["type"] == "interactive"
        interactive = send["payload"]["interactive"]
        assert interactive["type"] == "flow"
        assert len(bridge.fake_whatsapp.flows) == 1
        created = bridge.fake_whatsapp.flows[0]["id"]
        assert bridge.fake_whatsapp.published_flows == [created]
        # The ``contact`` field declared inputMode email, so its published Flow TextInput carries
        # Meta's input-type email (the email keyboard + Meta's own check); the value still returns
        # as the typed string, coerced only by the schema type (the integer below).
        flow_json = json.loads(bridge.fake_whatsapp.flows[0]["flow_json"])
        assert _text_input_by_name(flow_json, "contact")["input-type"] == "email"
        # The image block's link was fetched once at send and its picture embedded as base64.
        assert [image["src"] for image in flow_components_of_type(flow_json, "Image")] == [
            base64.b64encode(TINY_PNG).decode("ascii")
        ]
        assert sum(record.path == "/picture.png" for record in target_server.records) == pictures_fetched + 1
        # Every shape here is one Meta's controls check themselves (required, the integer's
        # whole-number pattern, a calendar date), so the Flow stays the static navigate Flow.
        assert "data_api_version" not in flow_json
        assert bridge.fake_whatsapp.flows[0]["endpoint_uri"] is None
        assert _text_input_by_name(flow_json, "amount")["pattern"] == "^-?[0-9]+$"
        assert flow_components_of_type(flow_json, "Footer")[-1]["on-click-action"]["name"] == "complete"
        params = interactive["action"]["parameters"]
        assert params["flow_id"] == created
        flow_token = params["flow_token"]

        # The completed form returns as an nfm_reply matched by the flow token; a Flow number
        # input arrives as a string, so the answer carries ``"4"``. The date picker returns a
        # ``YYYY-MM-DD`` string the decode leaves unchanged.
        reply = bridge.whatsapp_nfm_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            response={
                "flow_token": flow_token,
                "label": good_answer["label"],
                "amount": "4",
                "when": "2026-09-27",
                "contact": good_answer["contact"],
            },
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    # The Flow response is coerced to the schema's types (``"4"`` -> ``4``) and the
    # ``flow_token`` dropped — the caller gets the validated dict.
    assert resolved == good_answer


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_form_asks_differing_only_in_a_date_bound_share_one_flow_and_each_send_carries_its_bound(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    first_question = uniq("l7-bound-q1")
    second_question = uniq("l7-bound-q2")
    # The date's ``title`` is unique to this test, so no earlier test's Flow is the one reused here.
    title = uniq("l7-bound-title")

    def schema(min_date: str) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"when": {"type": "string", "format": "date", "title": title, "minDate": min_date}},
            "required": ["when"],
        }

    async def ask(question: str, wa_id: str, min_date: str) -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": schema(min_date),
                },
            )
        return result.data.answer

    async def answer(send: dict[str, Any], wa_id: str, when: str) -> None:
        flow_token = send["payload"]["interactive"]["action"]["parameters"]["flow_token"]
        reply = bridge.whatsapp_nfm_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=wa_id, response={"flow_token": flow_token, "when": when}
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text

    def sent_data(send: dict[str, Any]) -> dict[str, Any]:
        return send["payload"]["interactive"]["action"]["parameters"]["flow_action_payload"]["data"]

    first_wa_id, second_wa_id = _fresh_wa_id(), _fresh_wa_id()
    first_task = asyncio.create_task(ask(first_question, first_wa_id, "2026-09-01"))
    try:
        first = await wait_whatsapp_send(bridge.fake_whatsapp, first_question)
        # The published Flow binds the picker's lower bound to a screen-data carrier; the send
        # carries the bound's value.
        assert len(bridge.fake_whatsapp.flows) == 1
        created = bridge.fake_whatsapp.flows[0]["id"]
        flow_json = json.loads(bridge.fake_whatsapp.flows[0]["flow_json"])
        [picker] = flow_components_of_type(flow_json, "CalendarPicker")
        assert picker["min-date"] == "${data.when__min}"
        assert sent_data(first)["when__min"] == "2026-09-01"
        await answer(first, first_wa_id, "2026-09-27")
        assert await asyncio.wait_for(first_task, timeout=15.0) == {"when": "2026-09-27"}
    finally:
        await cancel_and_join(first_task)

    second_task = asyncio.create_task(ask(second_question, second_wa_id, "2026-10-01"))
    try:
        second = await wait_whatsapp_send(bridge.fake_whatsapp, second_question)
        # The second ask differs only in the bound's value: it opens the same published Flow,
        # nothing new is created or published, and its send carries its own bound.
        assert len(bridge.fake_whatsapp.flows) == 1
        assert bridge.fake_whatsapp.published_flows == [created]
        assert second["payload"]["interactive"]["action"]["parameters"]["flow_id"] == created
        assert sent_data(second)["when__min"] == "2026-10-01"

        # A date the first ask allowed falls before this ask's bound: the door rejects it and
        # re-sends the same Flow carrying this ask's bound again.
        await answer(second, second_wa_id, "2026-09-27")
        sends = await wait_channel_send_count(bridge.fake_whatsapp, second_question, 2)
        resend = sends[-1]
        assert resend["payload"]["interactive"]["action"]["parameters"]["flow_id"] == created
        assert sent_data(resend)["when__min"] == "2026-10-01"
        assert "Your last answer could not be accepted" in resend["payload"]["interactive"]["body"]["text"]

        await answer(resend, second_wa_id, "2026-10-02")
        assert await asyncio.wait_for(second_task, timeout=15.0) == {"when": "2026-10-02"}
    finally:
        await cancel_and_join(second_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_form_with_odd_property_names_maps_to_identifier_safe_flow_and_answers_under_original_key(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    # A schema property named with characters Meta's ${data.your_value} grammar forbids
    # still yields a publishable Flow: every component name/key/reference is identifier-safe,
    # and the completed form (which Meta relays keyed by the fields' human-readable LABELS)
    # answers under the ORIGINAL schema key.
    question = uniq("l7-odd-q")
    odd_key = "a.b=/c/4:d"
    label_value = uniq("l7-odd-label")
    schema = {
        "type": "object",
        "properties": {
            odd_key: {"type": "string", "title": "Label"},
            "amount": {"type": "integer", "title": "Amount"},
        },
        "required": [odd_key, "amount"],
    }
    good_answer = {odd_key: label_value, "amount": 5}
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": schema,
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        assert send["type"] == "interactive"
        assert send["payload"]["interactive"]["type"] == "flow"
        # The created Flow JSON carries ONLY identifier-safe wire names — the odd key never
        # leaks into a name/key/reference (it survives only as the field's label).
        assert len(bridge.fake_whatsapp.flows) == 1
        flow_json = json.loads(bridge.fake_whatsapp.flows[0]["flow_json"])
        _assert_flow_wire_names_identifier_safe(flow_json)
        assert odd_key not in json.dumps(_flow_control_names(flow_json))

        flow_token = send["payload"]["interactive"]["action"]["parameters"]["flow_token"]
        # Meta relays the completed form keyed by the fields' human-readable labels ("Label"
        # for the odd property, "Amount"); a number input arrives as a string.
        reply = bridge.whatsapp_nfm_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            response={"flow_token": flow_token, "Label": label_value, "Amount": "5"},
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    # The label-keyed reply mapped back to the schema keys and coerced ("5" -> 5).
    assert resolved == good_answer


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_form_controls_render_native_flow_components_and_answer_resolves(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    # A form ask carrying the four new controls, a per-page button label and a caller open-button
    # label publishes a Flow whose JSON draws each control natively, and a completed nfm_reply
    # resolves the ask with the chips enum string and the two range date strings.
    question = uniq("l7-ctrl-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": _CONTROLS_SCHEMA,
                    "pages": _CONTROLS_PAGES,
                    "wording": {"form": {"open": "Open the form"}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        interactive = send["payload"]["interactive"]
        assert interactive["type"] == "flow"
        # The caller's open-button label rides the chat message as the Flow CTA (not Flow JSON).
        assert interactive["action"]["parameters"]["flow_cta"] == "Open the form"

        flow_json = json.loads(bridge.fake_whatsapp.flows[0]["flow_json"])
        # The chips string enum (3 choices, inside Meta's 2..20) draws a single-pick ChipsSelector.
        chips = _component_by_name(flow_json, "ChipsSelector", "colour")
        assert chips["max-selected-items"] == 1
        # The one-choice chips field falls below Meta's floor and degrades to the default control —
        # a RadioButtonsGroup, never a ChipsSelector.
        assert [c["name"] for c in flow_components_of_type(flow_json, "ChipsSelector")] == ["colour"]
        assert _component_by_name(flow_json, "RadioButtonsGroup", "size")
        # The textarea string draws a TextArea carrying the declared maximum.
        assert _component_by_name(flow_json, "TextArea", "notes")["max-length"] == 600
        # The rangeStart date pair draws ONE range-mode CalendarPicker, keyed by the start, its two
        # ends labelled by their own titles (here their names) and the span carried as min/max-days
        # (Meta counts the difference, one less than the platform's inclusive day count).
        ranges = [c for c in flow_components_of_type(flow_json, "CalendarPicker") if c.get("mode") == "range"]
        assert len(ranges) == 1
        assert ranges[0]["name"] == "start"
        assert ranges[0]["label"] == {"start-date": "start", "end-date": "end"}
        assert ranges[0]["min-days"] == 1
        assert ranges[0]["max-days"] == 4
        # Its error-message is ONE binding to the start's error object, which the send's entry
        # data carries empty for both ends.
        assert ranges[0]["error-message"] == "${data.start__err}"
        entry_data = interactive["action"]["parameters"]["flow_action_payload"]["data"]
        assert entry_data["start__err"] == {"start-date": "", "end-date": ""}
        assert "end__err" not in entry_data
        # The page's button_label is the terminal screen's footer (the submit button).
        assert _terminal_footer_label(flow_json) == "Send it"

        flow_token = interactive["action"]["parameters"]["flow_token"]
        # The single-pick ChipsSelector returns a one-element list; the merged range returns one
        # {start-date, end-date} object under the start field's label.
        reply = bridge.whatsapp_nfm_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            response={
                "flow_token": flow_token,
                "colour": ["green"],
                "start": {"start-date": "2026-02-01", "end-date": "2026-02-04"},
            },
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    # The chips list unwrapped to the enum string, and the range object split onto the two date keys.
    assert resolved == {"colour": "green", "start": "2026-02-01", "end": "2026-02-04"}


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_form_range_pair_degrades_to_two_controls_when_a_sibling_depends_on_an_end(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-rangedep-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": _RANGE_WITH_DEPENDENT_SIBLING_SCHEMA,
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json = json.loads(bridge.fake_whatsapp.flows[0]["flow_json"])
        # A sibling's visibleWhen names the end, so the pair is NOT merged: no range-mode control,
        # and the two date fields draw as their own single-mode calendars, so ${form.end} resolves;
        # the split pair's span is the data endpoint's to check, so the Flow is endpoint-driven.
        assert [c for c in flow_components_of_type(flow_json, "CalendarPicker") if c.get("mode") == "range"] == []
        assert _component_by_name(flow_json, "CalendarPicker", "start")["mode"] == "single"
        assert _component_by_name(flow_json, "CalendarPicker", "end")["mode"] == "single"
        assert flow_json["data_api_version"] == "3.0"
    finally:
        await cancel_and_join(ask_task)


# A range with a time on each end, the times declared LAST in the schema: the merged range picker
# is followed by the start's time, then the end's time, each a text field.
_TIMED_RANGE_SCHEMA = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date", "title": "From"},
        "end": {"type": "string", "format": "date", "title": "To", "rangeStart": "start"},
        "start_time": {"type": "string", "format": "time", "title": "From time", "timeOf": "start"},
        "end_time": {"type": "string", "format": "time", "title": "To time", "timeOf": "end"},
    },
    "required": ["start", "end", "start_time", "end_time"],
}
_TIME_ORDER_WORD = "End time is before start"
_TIME_ORDER_SENTENCE = "The end time must be on or after the start time"
_TIMED_DAY = "2026-05-01"


async def _ask_whatsapp_form(bridge: BridgeHarness, arguments: dict) -> asyncio.Task:
    """Start a WhatsApp form ask on replica A; the task resolves with the answer."""

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool("ask", {"channel": "whatsapp", "answer_format": "form", **arguments})
        return result.data.answer

    return asyncio.create_task(ask())


def _timed_entries(start_time: str, end_time: str) -> dict:
    """The entries of the merged range picker and the two time fields, on one day."""
    return {
        "start": {"start-date": _TIMED_DAY, "end-date": _TIMED_DAY},
        "start_time": start_time,
        "end_time": end_time,
    }


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_timed_range_draws_each_time_after_the_picker_and_refuses_an_earlier_end_time(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-timed-q")
    wa_id = _fresh_wa_id()
    ask_task = await _ask_whatsapp_form(
        bridge, {"question": question, "recipient": wa_id, "schema": _TIMED_RANGE_SCHEMA}
    )
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json, flow_token, screen_data = _sent_flow(bridge, send)
        # The merged range picker, then the start's time, then the end's time.
        assert _flow_control_names(flow_json) == ["start", "start_time", "end_time"]
        assert _component_by_name(flow_json, "CalendarPicker", "start")["mode"] == "range"
        assert _text_input_by_name(flow_json, "end_time")["error-message"] == "${data.end_time__err}"

        # The same day with an earlier end time: the data endpoint keeps the person on the screen
        # and pins the channel's word on the END's time control.
        refused = await bridge.whatsapp_flow_exchange(
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form=_timed_entries("10:00", "09:00"),
                data=screen_data,
            )
        )
        assert refused["screen"] == "SCREEN_A", refused
        assert refused["data"]["end_time__err"] == _TIME_ORDER_WORD
        assert refused["data"]["start_time__err"] == ""
        assert refused["data"]["error_message"] == f"To time: {_TIME_ORDER_SENTENCE}"
        assert not ask_task.done()

        # A later end time completes the Flow; the labels come in drawing order.
        params = await _complete_flow(
            bridge,
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form=_timed_entries("10:00", "10:30"),
                data=refused["data"],
            ),
            wa_id,
            expected={"From": _TIMED_DAY, "From time": "10:00", "To": _TIMED_DAY, "To time": "10:30"},
        )
        assert list(params) == ["flow_token", "From", "From time", "To", "To time"]
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == {"start": _TIMED_DAY, "end": _TIMED_DAY, "start_time": "10:00", "end_time": "10:30"}


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_timed_range_refusal_reads_the_caller_words_on_the_end_time(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-timed-words-q")
    wa_id = _fresh_wa_id()
    words = "Pick a later end time"
    ask_task = await _ask_whatsapp_form(
        bridge,
        {
            "question": question,
            "recipient": wa_id,
            "schema": _TIMED_RANGE_SCHEMA,
            "wording": {"form": {"fields": {"end_time": {"invalid": words}}}},
        },
    )
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json, flow_token, screen_data = _sent_flow(bridge, send)
        refused = await bridge.whatsapp_flow_exchange(
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form=_timed_entries("10:00", "09:00"),
                data=screen_data,
            )
        )
        assert refused["data"]["end_time__err"] == words
        assert refused["data"]["error_message"] == f"To time: {words}"
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_range_with_a_start_time_only_completes_with_the_time_after_its_date(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-start-time-q")
    wa_id = _fresh_wa_id()
    schema = {
        "type": "object",
        "properties": {
            "start": _TIMED_RANGE_SCHEMA["properties"]["start"],
            "end": _TIMED_RANGE_SCHEMA["properties"]["end"],
            "start_time": _TIMED_RANGE_SCHEMA["properties"]["start_time"],
        },
        "required": ["start", "end", "start_time"],
    }
    ask_task = await _ask_whatsapp_form(bridge, {"question": question, "recipient": wa_id, "schema": schema})
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json, flow_token, screen_data = _sent_flow(bridge, send)
        assert _flow_control_names(flow_json) == ["start", "start_time"]
        params = await _complete_flow(
            bridge,
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form={"start": {"start-date": _TIMED_DAY, "end-date": "2026-05-03"}, "start_time": "09:00"},
                data=screen_data,
            ),
            wa_id,
            expected={"From": _TIMED_DAY, "From time": "09:00", "To": "2026-05-03"},
        )
        assert list(params) == ["flow_token", "From", "From time", "To"]
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == {"start": _TIMED_DAY, "end": "2026-05-03", "start_time": "09:00"}


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_timed_range_with_a_review_page_draws_and_reads_back_each_time_after_its_date(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-timed-review-q")
    wa_id = _fresh_wa_id()
    pages = [
        {
            "title": "Dates",
            "elements": [
                {"kind": "field", "name": "start"},
                {"kind": "field", "name": "end"},
                {"kind": "field", "name": "start_time"},
                {"kind": "field", "name": "end_time"},
            ],
        },
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    ask_task = await _ask_whatsapp_form(
        bridge, {"question": question, "recipient": wa_id, "schema": _TIMED_RANGE_SCHEMA, "pages": pages}
    )
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json, _, _ = _sent_flow(bridge, send)
        # A form with a review page merges no pair: two date pickers, each followed by its time.
        assert _flow_control_names(flow_json) == ["start", "start_time", "end", "end_time"]
        assert _component_by_name(flow_json, "CalendarPicker", "end")["mode"] == "single"
        readback = [
            child["text"]
            for child in flow_components_of_type(flow_json, "TextBody")
            if isinstance(child.get("text"), str) and "__val}" in child["text"]
        ]
        assert readback == [
            "From: ${data.start__val}",
            "From time: ${data.start_time__val}",
            "To: ${data.end__val}",
            "To time: ${data.end_time__val}",
        ]
    finally:
        await cancel_and_join(ask_task)


# A yes/no field read back on a review page: the readback line is an ``If`` on the field's
# carried value, choosing between two literal lines baked into the published Flow.
_BOOLEAN_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"agree": {"type": "boolean", "title": "Agree"}},
}
_BOOLEAN_REVIEW_PAGES = [
    {"title": "Ask", "elements": [{"kind": "field", "name": "agree"}]},
    {"title": "Review", "elements": [], "kind": "review"},
]


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_form_draws_a_display_element_between_the_fields_it_sits_between(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-between-q")
    wa_id = _fresh_wa_id()
    pages = [
        {
            "title": "Details",
            "elements": [
                {"kind": "field", "name": "label"},
                {"kind": "field", "name": "amount"},
                {"kind": "body", "text": "Between the fields"},
                {"kind": "field", "name": "when"},
                {"kind": "field", "name": "contact"},
            ],
        }
    ]
    ask_task = await _ask_whatsapp_form(
        bridge, {"question": question, "recipient": wa_id, "schema": _FORM_SCHEMA, "pages": pages}
    )
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        # Every shape here is one Meta's controls check themselves, so the Flow is the static
        # navigate Flow: no data endpoint, read straight from the published Flow JSON.
        flow_id = send["payload"]["interactive"]["action"]["parameters"]["flow_id"]
        created = next(flow for flow in bridge.fake_whatsapp.flows if flow["id"] == flow_id)
        assert created["endpoint_uri"] is None
        flow_json = json.loads(created["flow_json"])
        # The screen's children keep the page's element order: the body text sits between the
        # second and the third field's components.
        drawn = [
            child["name"] if "name" in child else child["text"]
            for screen in flow_json["screens"]
            for child in screen["layout"]["children"]
            if child.get("type") in {"TextInput", "CalendarPicker"}
            or (child.get("type") == "TextBody" and child.get("text") == "Between the fields")
        ]
        assert drawn == ["label", "amount", "Between the fields", "when", "contact"], flow_json
    finally:
        await cancel_and_join(ask_task)


def _boolean_readbacks(flow_json: dict) -> list[dict]:
    """Every review readback ``If`` across the Flow's screens: a condition on a carried value."""
    return [
        child
        for screen in flow_json["screens"]
        for child in screen["layout"]["children"]
        if child.get("type") == "If" and str(child.get("condition", "")).endswith("__val}")
    ]


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
@pytest.mark.parametrize(
    ("wording", "true_line", "false_line"),
    [
        pytest.param(
            {"form": {"fields": {"agree": {"true_label": "Agreed", "false_label": "Declined"}}}},
            "Agree: Agreed",
            "Agree: Declined",
            id="caller-words",
        ),
        pytest.param(None, "Agree: Yes", "Agree: No", id="built-in-words"),
    ],
)
async def test_boolean_review_readback_reads_the_callers_words_or_yes_and_no(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    wording: dict | None,
    true_line: str,
    false_line: str,
) -> None:
    question = uniq("l7-boolean-review-q")
    arguments: dict = {
        "question": question,
        "recipient": _fresh_wa_id(),
        "schema": _BOOLEAN_REVIEW_SCHEMA,
        "pages": _BOOLEAN_REVIEW_PAGES,
    }
    if wording is not None:
        arguments["wording"] = wording
    ask_task = await _ask_whatsapp_form(bridge, arguments)
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_id = send["payload"]["interactive"]["action"]["parameters"]["flow_id"]
        created = next(flow for flow in bridge.fake_whatsapp.flows if flow["id"] == flow_id)
        readbacks = _boolean_readbacks(json.loads(created["flow_json"]))
        assert len(readbacks) == 1, readbacks
        (readback,) = readbacks
        assert readback["condition"].endswith("agree__val}")
        assert readback["then"] == [{"type": "TextBody", "text": true_line}]
        assert readback["else"] == [{"type": "TextBody", "text": false_line}]
    finally:
        await cancel_and_join(ask_task)


# A form carrying a shape no Meta control checks natively: ``email`` declares ``format: email``,
# whose address shape only the platform's check at the data endpoint can catch inside the form.
_SHAPED_FORM_SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "title": "Label"},
        "email": {"type": "string", "format": "email", "title": "Email address"},
    },
    "required": ["label", "email"],
}

# The same shape on the first of two steps; the second step's ``note`` is required too, so a
# step advance that checked more than its own step's fields would refuse the advance.
_SHAPED_PAGED_SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "title": "Label"},
        "email": {"type": "string", "format": "email", "title": "Email address"},
        "note": {"type": "string", "title": "Note"},
    },
    "required": ["label", "email", "note"],
}
_SHAPED_PAGES = [
    {"title": "Contact", "elements": [{"kind": "field", "name": "label"}, {"kind": "field", "name": "email"}]},
    {"title": "Detail", "elements": [{"kind": "field", "name": "note"}]},
]

# A reacting form: changing ``tier`` runs the asker's reaction while ``email`` keeps its shape.
_SHAPED_REACTING_SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "title": "Label"},
        "tier": {"type": "string", "enum": ["gold", "silver"], "title": "Tier"},
        "email": {"type": "string", "format": "email", "title": "Email address"},
    },
    "required": ["label", "tier", "email"],
}

# The prefix the ``e2e_form_reaction`` probe writes in front of the picked tier when it re-fills
# ``label`` — kept in step with the probe's own constant.
_REACTION_LABEL_PREFIX = "picked "

# The tier whose pick makes the ``e2e_form_reaction`` probe clear ``label`` — kept in step with the
# probe's own constant.
_REACTION_CLEARING_TIER = "plain"

# The reacting form with the clearing tier among its choices — its own Flow, never the cached one
# the shaped reacting form published.
_CLEARING_REACTING_SCHEMA = {
    **_SHAPED_REACTING_SCHEMA,
    "properties": {
        **_SHAPED_REACTING_SCHEMA["properties"],
        "tier": {"type": "string", "enum": ["gold", "silver", _REACTION_CLEARING_TIER], "title": "Tier"},
    },
}

# This channel's word for a broken ``format: email`` in the field, and the platform's sentence
# the screen's error line names it with.
_EMAIL_FIELD_WORD = "Use name@example.com"
_EMAIL_SENTENCE = "Enter a valid email address"


def _sent_flow(bridge: BridgeHarness, send: dict) -> tuple[dict, str, dict]:
    """The published Flow JSON a form send opens, its flow token and the entry screen's data.

    Asserts the Flow published endpoint-driven against the configured data endpoint (a shape
    the endpoint checks makes it so) and that the send navigates to the entry screen.
    """
    parameters = send["payload"]["interactive"]["action"]["parameters"]
    created = next(flow for flow in bridge.fake_whatsapp.flows if flow["id"] == parameters["flow_id"])
    assert created["endpoint_uri"] == bridge.stack.config.env["CHANNEL_WHATSAPP_FLOW_ENDPOINT_URI"]
    flow_json = json.loads(created["flow_json"])
    assert flow_json["data_api_version"] == "3.0"
    assert parameters["flow_action"] == "navigate"
    assert parameters["flow_action_payload"]["screen"] == "SCREEN_A"
    return flow_json, parameters["flow_token"], parameters["flow_action_payload"]["data"]


async def _complete_flow(
    bridge: BridgeHarness, request: dict, wa_id: str, *, expected: dict[str, str], port: int | None = None
) -> dict:
    """Fire the completing ``request``, check the completion params, and relay them as the nfm_reply.

    Returns the completion params as the endpoint answered them, in their order.
    """
    completed = await bridge.whatsapp_flow_exchange(request)
    assert completed["screen"] == "SUCCESS", completed
    params = completed["data"]["extension_message_response"]["params"]
    assert params == {"flow_token": request["flow_token"], **expected}
    reply = bridge.whatsapp_nfm_reply(phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=wa_id, response=params)
    resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=port or bridge.stack.port_b)
    assert resp.status_code == 200, resp.text
    return params


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_shape_checked_form_refuses_a_bad_email_inside_the_form_then_completes(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-shape-q")
    label = uniq("l7-shape-label")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": _SHAPED_FORM_SCHEMA,
                    "wording": {"form": {"fields": {"email": {"invalid": "Enter your full address"}}}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json, flow_token, screen_data = _sent_flow(bridge, send)
        assert _text_input_by_name(flow_json, "email")["error-message"] == "${data.email__err}"

        # The person types "dhdhdh" and taps the published submit: the platform's check at the data
        # endpoint keeps them on the screen, the field shows the caller's sentence and the screen
        # the label line. The answer is the screen's whole data, each control as the person left it.
        refused = await bridge.whatsapp_flow_exchange(
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form={"label": label, "email": "dhdhdh"},
                data=screen_data,
            )
        )
        assert refused == {
            "screen": "SCREEN_A",
            "data": {
                **screen_data,
                "label__init": label,
                "email__init": "dhdhdh",
                "label__err": "",
                "email__err": "Enter your full address",
                "error_message": "Email address: Enter your full address",
            },
        }
        assert not ask_task.done()

        # A valid address completes the Flow; Meta relays the completion params as the nfm_reply,
        # which answers the ask with the typed dict.
        await _complete_flow(
            bridge,
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form={"label": label, "email": "alice@example.org"},
                data=refused["data"],
            ),
            wa_id,
            expected={"Label": label, "Email address": "alice@example.org"},
        )
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == {"label": label, "email": "alice@example.org"}


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_shape_checked_step_refuses_its_own_bad_email_and_advances_on_a_good_one(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-shape-step-q")
    label = uniq("l7-shape-step-label")
    note = uniq("l7-shape-step-note")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": _SHAPED_PAGED_SCHEMA,
                    "pages": _SHAPED_PAGES,
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json, flow_token, screen_data = _sent_flow(bridge, send)

        # The first step's published Footer advances the step: a bad email there is refused on the
        # step itself with this channel's word, while the second step's empty required ``note`` is
        # not this step's to check.
        refused = await bridge.whatsapp_flow_exchange(
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form={"label": label, "email": "dhdhdh"},
                data=screen_data,
            )
        )
        assert refused == {
            "screen": "SCREEN_A",
            "data": {
                **screen_data,
                "label__init": label,
                "email__init": "dhdhdh",
                "label__err": "",
                "email__err": _EMAIL_FIELD_WORD,
                "error_message": f"Email address: {_EMAIL_SENTENCE}",
            },
        }

        # A good address advances to the second step, carrying the first step's values on: the
        # answer is exactly the data the second screen declares.
        advanced = await bridge.whatsapp_flow_exchange(
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form={"label": label, "email": "alice@example.org"},
                data=refused["data"],
            )
        )
        assert advanced["screen"] == "SCREEN_B", advanced
        second = next(entry for entry in flow_json["screens"] if entry["id"] == "SCREEN_B")
        assert set(advanced["data"]) == set(second["data"])
        assert advanced["data"]["label__val"] == label
        assert advanced["data"]["email__val"] == "alice@example.org"
        assert not ask_task.done()

        # The second step's published submit completes the form with every step's values.
        await _complete_flow(
            bridge,
            whatsapp_flow_action_request(
                flow_json, screen="SCREEN_B", flow_token=flow_token, form={"note": note}, data=advanced["data"]
            ),
            wa_id,
            expected={"Label": label, "Email address": "alice@example.org", "Note": note},
        )
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == {"label": label, "email": "alice@example.org", "note": note}


# A required Dropdown and a required date, each shown for several values of ``kind`` and so drawn
# as one control per case, which alone makes the form endpoint-driven.
_MULTI_VALUE_TARGETS = ["t1", "t2", "t3", "t4", "t5", "t6"]
_MULTI_VALUE_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["a", "b", "c"], "title": "Kind"},
        "target": {
            "type": "string",
            "enum": _MULTI_VALUE_TARGETS,
            "title": "Target",
            "visibleWhen": {"field": "kind", "in": ["a", "b"]},
        },
        "day": {"type": "string", "format": "date", "title": "Day", "visibleWhen": {"field": "kind", "in": ["a", "c"]}},
    },
    "required": ["kind", "target", "day"],
}


def _if_conditions_of(children: list[dict], name: str, conditions: tuple[str, ...] = ()) -> tuple[str, ...] | None:
    # The ``If`` conditions enclosing the control ``name``, outermost first.
    for child in children:
        if child.get("type") == "If":
            found = _if_conditions_of(child["then"], name, (*conditions, child["condition"]))
            if found is not None:
                return found
        elif child.get("name") == name:
            return conditions
    return None


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
@pytest.mark.parametrize(
    ("wording", "required_sentence"),
    [
        pytest.param(None, "This field is required", id="default-sentence"),
        # The required sentence rides the endpoint's answer, not the Flow JSON; the caller case
        # also sets a form title, so it publishes a Flow of its own that the stub (reset before
        # each spec) records.
        pytest.param(
            {"form": {"title": "Targets", "fields": {"target": {"required": "Pick a target first"}}}},
            "Pick a target first",
            id="caller-required",
        ),
    ],
)
async def test_multi_value_visible_when_fields_answer_from_the_shown_case_and_an_empty_one_is_required(
    bridge: BridgeHarness, uniq: Callable[[str], str], wording: dict | None, required_sentence: str
) -> None:
    question = uniq("l7-multi-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        arguments: dict = {
            "question": question,
            "channel": "whatsapp",
            "recipient": wa_id,
            "answer_format": "form",
            "schema": _MULTI_VALUE_SCHEMA,
        }
        if wording is not None:
            arguments["wording"] = wording
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool("ask", arguments)
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json, flow_token, screen_data = _sent_flow(bridge, send)
        children = flow_json["screens"][0]["layout"]["children"]
        # Each field is one control per case, each under its own ``If`` on one value.
        assert flow_json["data_api_version"] == "3.0"
        for name, condition in (
            ("target__a", "${form.kind} == 'a'"),
            ("target__b", "${form.kind} == 'b'"),
            ("day__a", "${form.kind} == 'a'"),
            ("day__c", "${form.kind} == 'c'"),
        ):
            assert _if_conditions_of(children, name) == (condition,), name
        for case in ("target__a", "target__b"):
            assert _component_by_name(flow_json, "Dropdown", case)["required"] is True
        for case in ("day__a", "day__c"):
            assert _component_by_name(flow_json, "CalendarPicker", case)["required"] is True

        # ``kind`` b draws ``target__b`` and hides both days; the undrawn cases carry stale values the
        # endpoint must ignore. The person leaves the shown target empty and taps submit: the
        # platform's check keeps them on the screen naming the empty shown field only, in the
        # caller's ``required`` sentence when the ask set one.
        undrawn = {"target__a": "t1", "day__a": "2026-01-05", "day__c": "2026-01-06"}
        refused = await bridge.whatsapp_flow_exchange(
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form={"kind": "b", "target__b": "", **undrawn},
                data=screen_data,
            )
        )
        assert refused["screen"] == "SCREEN_A", refused
        assert refused["data"]["target__err"] == required_sentence
        assert refused["data"]["day__err"] == ""
        assert refused["data"]["error_message"] == f"Target: {required_sentence}"
        assert not ask_task.done()

        # Picking a target completes the form with the shown case's answer under the field's own key.
        await _complete_flow(
            bridge,
            whatsapp_flow_action_request(
                flow_json,
                screen="SCREEN_A",
                flow_token=flow_token,
                form={"kind": "b", "target__b": "t2", **undrawn},
                data=refused["data"],
            ),
            wa_id,
            expected={"Kind": "b", "Target": "t2"},
        )
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_join(ask_task)

    assert resolved == {"kind": "b", "target": "t2"}


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "probe-tools",
    "setting:seeded-access-control",
    "store:redis",
    "topology:replicas",
)
async def test_reacting_form_runs_its_field_reaction_over_a_bad_email_and_its_submit_refuses_it(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-shape-react-q")
    wa_id = _fresh_wa_id()
    caller_key = await bridge.mint_key(user_id=uniq("l7-shape-react-key"), scopes=["e2e-all"])

    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=caller_key) as mcp:
        parked = await mcp.call_tool(
            "e2e_reacting_form_ask",
            {
                "question": question,
                "channel": "whatsapp",
                "recipient": wa_id,
                "schema": _SHAPED_REACTING_SCHEMA,
                "reactions": {"field_changed": ["tier"]},
                "expiry_seconds": 120.0,
            },
        )
    interaction_id = parked.data["interaction_id"]
    send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
    flow_json, flow_token, screen_data = _sent_flow(bridge, send)
    assert flow_token == interaction_id

    # Picking a tier fires the published ``tier`` control's own action: the reaction runs with the
    # values filled so far — the bad email among them, since a field change is not a submit — and
    # its update re-fills the label on the same screen. The answer is the screen's whole data, each
    # control as the person left it and the update on top.
    typed = {"label": "", "tier": "gold", "email": "dhdhdh"}
    changed = await bridge.whatsapp_flow_exchange(
        whatsapp_flow_action_request(
            flow_json, screen="SCREEN_A", flow_token=flow_token, form=typed, data=screen_data, control="tier"
        )
    )
    assert changed == {
        "screen": "SCREEN_A",
        "data": {
            **screen_data,
            "tier__init": "gold",
            "email__init": "dhdhdh",
            "label__init": f"{_REACTION_LABEL_PREFIX}gold",
        },
    }
    reactions = await wait_probe_record(bridge, f"form_reaction:{interaction_id}")
    assert [(entry["event"], entry["values"]) for entry in reactions] == [
        ({"kind": "field_changed", "field": "tier"}, typed)
    ]

    # The submit still meets the email's shape: refused inside the form with this channel's word.
    filled = {**typed, "label": f"{_REACTION_LABEL_PREFIX}gold"}
    refused = await bridge.whatsapp_flow_exchange(
        whatsapp_flow_action_request(
            flow_json, screen="SCREEN_A", flow_token=flow_token, form=filled, data=changed["data"]
        )
    )
    assert refused == {
        "screen": "SCREEN_A",
        "data": {
            **changed["data"],
            "label__err": "",
            "tier__err": "",
            "email__err": _EMAIL_FIELD_WORD,
            "error_message": f"Email address: {_EMAIL_SENTENCE}",
        },
    }

    # A good address completes the form, and the answer resumes the parked ask.
    await _complete_flow(
        bridge,
        whatsapp_flow_action_request(
            flow_json,
            screen="SCREEN_A",
            flow_token=flow_token,
            form={**filled, "email": "alice@example.org"},
            data=refused["data"],
        ),
        wa_id,
        expected={"Label": f"{_REACTION_LABEL_PREFIX}gold", "Tier": "gold", "Email address": "alice@example.org"},
    )
    resumed = await wait_probe_record(bridge, f"async_resume:{interaction_id}", deadline=20.0)
    assert [entry["branch"] for entry in resumed] == ["answer"]
    assert json.loads(resumed[0]["value"]) == {
        "label": f"{_REACTION_LABEL_PREFIX}gold",
        "tier": "gold",
        "email": "alice@example.org",
    }


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "probe-tools",
    "setting:seeded-access-control",
    "store:redis",
    "topology:replicas",
)
async def test_reacting_form_field_reaction_clears_a_field_it_had_set(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-clear-react-q")
    wa_id = _fresh_wa_id()
    caller_key = await bridge.mint_key(user_id=uniq("l7-clear-react-key"), scopes=["e2e-all"])

    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=caller_key) as mcp:
        await mcp.call_tool(
            "e2e_reacting_form_ask",
            {
                "question": question,
                "channel": "whatsapp",
                "recipient": wa_id,
                "schema": _CLEARING_REACTING_SCHEMA,
                "reactions": {"field_changed": ["tier"]},
                "expiry_seconds": 120.0,
            },
        )
    send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
    flow_json, flow_token, screen_data = _sent_flow(bridge, send)

    # A gold pick re-fills the label on the same screen.
    set_typed = {"label": "", "tier": "gold", "email": ""}
    filled = await bridge.whatsapp_flow_exchange(
        whatsapp_flow_action_request(
            flow_json, screen="SCREEN_A", flow_token=flow_token, form=set_typed, data=screen_data, control="tier"
        )
    )
    assert filled["screen"] == "SCREEN_A", filled
    assert filled["data"]["label__init"] == f"{_REACTION_LABEL_PREFIX}gold"

    # The clearing pick answers a ``None`` label: the screen's whole data comes back with the label
    # control emptied and every other control as the person left it.
    clear_typed = {"label": f"{_REACTION_LABEL_PREFIX}gold", "tier": _REACTION_CLEARING_TIER, "email": ""}
    cleared = await bridge.whatsapp_flow_exchange(
        whatsapp_flow_action_request(
            flow_json, screen="SCREEN_A", flow_token=flow_token, form=clear_typed, data=filled["data"], control="tier"
        )
    )
    assert cleared == {
        "screen": "SCREEN_A",
        "data": {
            **filled["data"],
            "tier__init": _REACTION_CLEARING_TIER,
            "email__init": "",
            "label__init": "",
        },
    }


# A reacting form whose ``tier`` picks drive the ``e2e_form_reaction`` probe's three answers: a
# re-filled label (gold), a raise (silver) and a field error on ``tier`` (bronze).
_LINED_REACTING_SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "title": "Label"},
        "tier": {"type": "string", "enum": ["gold", "silver", "bronze"], "title": "Tier"},
        "email": {"type": "string", "format": "email", "title": "Email address"},
    },
    "required": ["label", "tier", "email"],
}

# The reason the platform's reaction door gives when the probe raises on a silver pick.
_REACTION_RAISED_REASON = "reaction handler 'e2e_form_reaction' failed"


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "probe-tools",
    "setting:seeded-access-control",
    "store:redis",
    "topology:replicas",
)
async def test_data_endpoint_answers_in_the_callers_error_line_and_could_not_update_line(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-lines-q")
    wa_id = _fresh_wa_id()
    caller_key = await bridge.mint_key(user_id=uniq("l7-lines-key"), scopes=["e2e-all"])
    error_line = "Some answers need a second look"

    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=caller_key) as mcp:
        await mcp.call_tool(
            "e2e_reacting_form_ask",
            {
                "question": question,
                "channel": "whatsapp",
                "recipient": wa_id,
                "schema": _LINED_REACTING_SCHEMA,
                "reactions": {"field_changed": ["tier"]},
                "expiry_seconds": 120.0,
                "wording": {"form": {"error_line": error_line, "update_failed": "No update ({reason})"}},
            },
        )
    send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
    flow_json, flow_token, screen_data = _sent_flow(bridge, send)

    # A reaction that raises keeps the screen and shows the caller's could-not-update line, its
    # {reason} filled with the reaction door's own reason.
    raised = await bridge.whatsapp_flow_exchange(
        whatsapp_flow_action_request(
            flow_json,
            screen="SCREEN_A",
            flow_token=flow_token,
            form={"label": "", "tier": "silver", "email": ""},
            data=screen_data,
            control="tier",
        )
    )
    assert raised["screen"] == "SCREEN_A", raised
    assert raised["data"]["error_message"] == f"No update ({_REACTION_RAISED_REASON})"

    # A reaction's field errors ride the pop-up summary, which is the caller's error line in place
    # of the built-in "Label: sentence".
    refused_by_reaction = await bridge.whatsapp_flow_exchange(
        whatsapp_flow_action_request(
            flow_json,
            screen="SCREEN_A",
            flow_token=flow_token,
            form={"label": "", "tier": "bronze", "email": ""},
            data=raised["data"],
            control="tier",
        )
    )
    assert refused_by_reaction["screen"] == "SCREEN_A", refused_by_reaction
    assert refused_by_reaction["data"]["error_message"] == error_line

    # The platform's shape check on submit refuses the bad address in the caller's error line too.
    refused_by_shape = await bridge.whatsapp_flow_exchange(
        whatsapp_flow_action_request(
            flow_json,
            screen="SCREEN_A",
            flow_token=flow_token,
            form={"label": "x", "tier": "gold", "email": "dhdhdh"},
            data=refused_by_reaction["data"],
        )
    )
    assert refused_by_shape["screen"] == "SCREEN_A", refused_by_shape
    assert refused_by_shape["data"]["email__err"] == _EMAIL_FIELD_WORD
    assert refused_by_shape["data"]["error_message"] == error_line


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_form_wording_title_sets_the_single_screen_title(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-title-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": {"type": "object", "properties": {"label": {"type": "string"}}},
                    "wording": {"form": {"title": "Form details"}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json = json.loads(bridge.fake_whatsapp.flows[0]["flow_json"])
        # A page-less form's single screen takes the caller's wording.form.title as its top-bar title.
        assert flow_json["screens"][0]["title"] == "Form details"
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_form_open_label_is_reused_on_the_door_rejection_resend(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-resend-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": {
                        "type": "object",
                        "properties": {"amount": {"type": "integer"}},
                        "required": ["amount"],
                    },
                    "wording": {"form": {"open": "Start now"}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        first = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        assert first["payload"]["interactive"]["action"]["parameters"]["flow_cta"] == "Start now"
        flow_token = first["payload"]["interactive"]["action"]["parameters"]["flow_token"]

        # A mismatched answer (a non-integer) is door-rejected and the channel recovers by
        # RE-SENDING a fresh Flow for the same ask — carrying the SAME open-button label.
        reply = bridge.whatsapp_nfm_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            response={"flow_token": flow_token, "amount": "not-a-number"},
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        sends = await wait_channel_send_count(bridge.fake_whatsapp, question, 2)
        resend = sends[-1]
        assert resend["payload"]["interactive"]["type"] == "flow"
        assert resend["payload"]["interactive"]["action"]["parameters"]["flow_cta"] == "Start now"
        assert resend["payload"]["interactive"]["body"]["text"].endswith(
            "Your last answer could not be accepted: amount: Enter a whole number"
        )
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_select_list_button_reads_the_caller_choice_wording_label(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-choicelbl-q")
    # > 3 options render as an interactive list, whose opening button reads the caller's label.
    options = ["North", "South", "East", "West", "Central"]
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "select",
                    "options": options,
                    "wording": {"choice": {"label": "Pick a region"}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        interactive = send["payload"]["interactive"]
        assert interactive["type"] == "list"
        # The list-opening button carries the caller's wording.choice.label, not the default "Choose an option".
        assert interactive["action"]["button"] == "Pick a region"
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_page_less_form_footer_reads_the_caller_submit_label(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-submit-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": {"type": "object", "properties": {"label": {"type": "string"}}},
                    "wording": {"form": {"submit": "Send answers"}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_json = json.loads(bridge.fake_whatsapp.flows[0]["flow_json"])
        # A page-less form's single screen draws the caller's wording.form.submit as the terminal
        # footer (the submit button), not the generic "Submit".
        assert _terminal_footer_label(flow_json) == "Send answers"
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_numbered_text_select_reads_the_caller_reply_hint(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-hint-q")
    # 11 options exceed the list-row cap -> the numbered-text fallback, whose type-an-option line
    # the caller's wording.choice.reply_hint replaces (the default is covered by the over-cap test).
    options = [f"Choice {index}" for index in range(1, 12)]
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "select",
                    "options": options,
                    "wording": {"choice": {"reply_hint": "Type an option exactly."}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        assert send["type"] == "text"
        assert "Type an option exactly." in send["body"]
        assert "Reply with the text of one option." not in send["body"]
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_confirm_tier1_link_line_reads_the_caller_template(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-link-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "confirm",
                    "wording": {"lines": {"answer_link": "Tap to reply: {url}"}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        send = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        assert send["type"] == "text"
        body = send["body"]
        # A Tier-1 confirm ask draws the caller's wording.lines.answer_link with its {url} token
        # filled by the callback link; the default "Answer here:" line is replaced.
        assert "Tap to reply: " in body
        assert "/api/interactions/callback/" in body
        assert "{url}" not in body
        assert "Answer here:" not in body
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_door_rejection_resend_carries_the_caller_rejected_sentence(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-reject-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": {
                        "type": "object",
                        "properties": {"amount": {"type": "integer"}},
                        "required": ["amount"],
                    },
                    "wording": {"answer": {"rejected": "Not accepted — {reason} — try again."}},
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        first = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_token = first["payload"]["interactive"]["action"]["parameters"]["flow_token"]

        # A mismatched answer (a non-integer) is door-rejected; the channel recovers by re-sending a
        # fresh Flow whose body carries the caller's refusal sentence off the pending record — proof
        # the record round-tripped on_mismatch (the RETRY re-send) and wording. The {reason} token is
        # filled with the door's own reason, and the generic lead is replaced.
        reply = bridge.whatsapp_nfm_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            response={"flow_token": flow_token, "amount": "not-a-number"},
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        sends = await wait_channel_send_count(bridge.fake_whatsapp, question, 2)
        body = sends[-1]["payload"]["interactive"]["body"]["text"]
        # The door's plain sentence rides led by the refused field's label.
        assert "Not accepted — amount: Enter a whole number — try again." in body
        assert "{reason}" not in body
        assert "Your last answer could not be accepted:" not in body
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_door_rejection_resend_carries_the_callers_error_line_in_place_of_the_doors_reason(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("l7-reject-line-q")
    wa_id = _fresh_wa_id()

    async def ask() -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": {
                        "type": "object",
                        "properties": {"amount": {"type": "integer"}},
                        "required": ["amount"],
                    },
                    "wording": {
                        "form": {"error_line": "Check the amount"},
                        "answer": {"rejected": "Not accepted — {reason}."},
                    },
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        first = await wait_whatsapp_send(bridge.fake_whatsapp, question)
        flow_token = first["payload"]["interactive"]["action"]["parameters"]["flow_token"]

        # The door refuses the non-integer; the re-sent Flow's body fills the caller's refusal
        # sentence with the caller's error line, never the door's own English reason.
        reply = bridge.whatsapp_nfm_reply(
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            wa_id=wa_id,
            response={"flow_token": flow_token, "amount": "not-a-number"},
        )
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, reply, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text
        sends = await wait_channel_send_count(bridge.fake_whatsapp, question, 2)
        body = sends[-1]["payload"]["interactive"]["body"]["text"]
        assert "Not accepted — Check the amount." in body
        assert "Enter a whole number" not in body
    finally:
        await cancel_and_join(ask_task)


@pytest.mark.needs(
    "kind:channels:whatsapp", "helper:whatsapp", "setting:router:notifications", "setting:tool:notify_user"
)
async def test_notify_media_sends_body_then_one_image_per_item(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    marker = uniq("l7-media")
    wa_id = _fresh_wa_id()  # freeform media reaches any recipient (no allowlist fence)
    image_a = f"https://cdn.example.com/{marker}-a.jpg"
    image_b = f"https://cdn.example.com/{marker}-b.jpg"

    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
        result = await mcp.call_tool(
            "notify_user",
            {
                "message": marker,
                "channel": "whatsapp",
                "recipient": wa_id,
                "media": [
                    {"kind": "image", "url": image_a, "caption": f"{marker} first"},
                    {"kind": "image", "url": image_b, "caption": f"{marker} second"},
                ],
            },
        )
    assert "notification sent via 'whatsapp'" in tool_text(result)

    sends = [record for record in bridge.fake_whatsapp.sent if record["to"] == wa_id]
    # The freeform body first, then one image message per item, each with its own wamid.
    assert [record["type"] for record in sends] == ["text", "image", "image"]
    assert sends[0]["body"] == marker
    assert sends[1]["payload"]["image"] == {"link": image_a, "caption": f"{marker} first"}
    assert sends[2]["payload"]["image"] == {"link": image_b, "caption": f"{marker} second"}
    assert all(record["wamid"] for record in sends)


@pytest.mark.needs(
    "kind:channels:whatsapp", "helper:whatsapp", "setting:router:notifications", "setting:tool:notify_user"
)
async def test_notify_interactive_options_render_native_with_header_and_footer(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    """Composed-path proof for the rich notify vocabulary end to end over the live stack:
    ``notify_user`` carries typed reply + link options, a media header and a footer, and the
    whatsapp renderer emits ONE native interactive-buttons message whose wire payload carries
    the reply buttons, the link option as a body line, the image header object and the footer
    — contract model → skeleton ``notify_user`` operation → channel renderer → FakeWhatsApp
    wire, the same path an operator's rich notification travels."""
    marker = uniq("l7-rich")
    wa_id = _fresh_wa_id()  # freeform interactive reaches any recipient (no allowlist fence)
    header_url = f"https://cdn.example.com/{marker}-hdr.png"
    docs_url = f"https://docs.example.com/{marker}"

    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
        result = await mcp.call_tool(
            "notify_user",
            {
                "message": marker,
                "channel": "whatsapp",
                "recipient": wa_id,
                "options": [
                    {"kind": "reply", "text": "Yes"},
                    {"kind": "reply", "text": "No"},
                    {"kind": "link", "label": "Docs", "url": docs_url},
                ],
                "header": {"kind": "image", "url": header_url},
                "footer": "powered by tai42",
            },
        )
    assert "notification sent via 'whatsapp'" in tool_text(result)

    sends = [record for record in bridge.fake_whatsapp.sent if record["to"] == wa_id]
    assert len(sends) == 1  # one native interactive frame, not a text downgrade
    interactive = sends[0]["payload"]["interactive"]
    # The reply options render as native reply buttons, one per reply option, in order.
    assert sends[0]["type"] == "interactive"
    assert interactive["type"] == "button"
    assert [button["reply"]["title"] for button in interactive["action"]["buttons"]] == ["Yes", "No"]
    # A reply-buttons interactive carries no URL button, so the link option is appended to the
    # body as a "label: url" line — surfaced, never silently dropped.
    assert marker in interactive["body"]["text"]
    assert f"Docs: {docs_url}" in interactive["body"]["text"]
    # The media header and the footer ride the same interactive frame.
    assert interactive["header"] == {"type": "image", "image": {"link": header_url}}
    assert interactive["footer"] == {"text": "powered by tai42"}


@pytest.mark.needs(
    "kind:channels:whatsapp", "helper:whatsapp", "setting:router:notifications", "setting:tool:notify_user"
)
async def test_notify_template_sends_template_payload_to_allowlisted_recipient(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    name = uniq("l7_tmpl")
    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
        result = await mcp.call_tool(
            "notify_user",
            {
                "message": f"{name} human-readable equivalent",
                "channel": "whatsapp",
                # env-allowlisted -> the template recipient fence admits it.
                "recipient": BRIDGE_WHATSAPP_CLIENT,
                # ``parameters`` is the channel-owned opaque object; this channel reads its own
                # ``body_parameters`` shape out of it.
                "template": {"name": name, "language": "en_US", "parameters": {"body_parameters": ["Ada", "3pm"]}},
            },
        )
    assert "notification sent via 'whatsapp'" in tool_text(result)

    sends = bridge.fake_whatsapp.payloads_matching(name)
    assert len(sends) == 1
    assert sends[0]["type"] == "template"
    assert sends[0]["to"] == BRIDGE_WHATSAPP_CLIENT
    template = sends[0]["payload"]["template"]
    assert template["name"] == name
    assert template["language"] == {"code": "en_US"}
    assert template["components"] == [
        {"type": "body", "parameters": [{"type": "text", "text": "Ada"}, {"type": "text", "text": "3pm"}]}
    ]


@pytest.mark.needs("kind:channels:twilio", "helper:twilio", "setting:router:notifications", "setting:tool:notify_user")
async def test_notify_rich_content_capability_and_channel_guards(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    marker = uniq("l7-guard")
    media = [{"kind": "image", "url": f"https://cdn.example.com/{marker}.jpg"}]
    template = {"name": f"{marker}_t", "language": "en_US"}

    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
        # Twilio advertises ``supports_media_notifications`` (real MMS/WhatsApp media), so
        # a media notify is DELIVERED — each image rides as an MMS ``MediaUrl`` attachment,
        # never a 501 and never a silent downgrade that drops the media.
        media_ok = await mcp.call_tool(
            "notify_user",
            {"message": marker, "channel": "twilio", "recipient": BRIDGE_TWILIO_CLIENT, "media": media},
            raise_on_error=False,
        )
        assert not media_ok.is_error, tool_text(media_ok)
        assert "notification sent via 'twilio'" in tool_text(media_ok)

        # Templates remain a genuinely unsupported capability on twilio (a vendor
        # WhatsApp-Cloud construct); the guard still fires -> 501, never a freeform downgrade.
        template_501 = await mcp.call_tool(
            "notify_user",
            {"message": marker, "channel": "twilio", "recipient": BRIDGE_TWILIO_CLIENT, "template": template},
            raise_on_error=False,
        )
        assert template_501.is_error
        assert "does not support template notifications" in tool_text(template_501)

        # Rich content with NO named channel is RECORDED to the internal sink (parity
        # with the channel path) — the host inbox renders the stored media/template itself.
        media_sink = await mcp.call_tool("notify_user", {"message": marker, "media": media}, raise_on_error=False)
        assert not media_sink.is_error, tool_text(media_sink)
        assert "recorded to the internal sink" in tool_text(media_sink)

        template_sink = await mcp.call_tool(
            "notify_user", {"message": marker, "template": template}, raise_on_error=False
        )
        assert not template_sink.is_error, tool_text(template_sink)
        assert "recorded to the internal sink" in tool_text(template_sink)

    # The one dispatch twilio was asked for is the supported media send, carrying the image
    # url as an MMS attachment. The refused template send and the channel-less sends left
    # nothing on the wire — their guards fired before twilio was ever asked.
    twilio_sends = bridge.fake_twilio.sends_matching(marker)
    assert len(twilio_sends) == 1
    assert twilio_sends[0]["to"] == BRIDGE_TWILIO_CLIENT
    assert twilio_sends[0]["media_urls"] == [media[0]["url"]]


@pytest.mark.needs(
    "kind:channels:whatsapp", "helper:whatsapp", "setting:router:notifications", "setting:tool:notify_user"
)
async def test_freeform_notify_reaches_an_unlisted_recipient(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    # WhatsApp diverges from telegram/slack/twilio by design: a freeform send is unfenced
    # (Meta's own 24-hour window is the fence), so an unlisted recipient succeeds.
    marker = uniq("l7-freeform")
    wa_id = _fresh_wa_id()
    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
        result = await mcp.call_tool("notify_user", {"message": marker, "channel": "whatsapp", "recipient": wa_id})
    assert "notification sent via 'whatsapp'" in tool_text(result)

    sends = bridge.fake_whatsapp.sends_matching(marker)
    assert len(sends) == 1
    assert sends[0]["to"] == wa_id
    assert sends[0]["type"] == "text"


@pytest.mark.needs(
    "kind:channels:whatsapp", "helper:whatsapp", "setting:router:notifications", "setting:tool:notify_user"
)
async def test_template_to_cold_unlisted_recipient_is_refused(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    marker = uniq("l7-cold")
    wa_id = _fresh_wa_id()  # never allowlisted, never seen inbound
    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
        result = await mcp.call_tool(
            "notify_user",
            {
                "message": f"{marker} body",
                "channel": "whatsapp",
                "recipient": wa_id,
                "template": {"name": marker, "language": "en_US"},
            },
            raise_on_error=False,
        )
    assert result.is_error
    assert "refused" in tool_text(result)
    assert bridge.fake_whatsapp.payloads_matching(marker) == []


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "helper:llm",
    "helper:whatsapp",
    "setting:router:notifications",
    "setting:seeded-access-control",
    "setting:tool:notify_user",
    "topology:replicas",
)
async def test_template_to_known_contact_recipient_succeeds(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    marker = uniq("l7-known")
    wa_id = _fresh_wa_id()  # unlisted, but about to open Meta's window
    # A reply in case the priming inbound routes to a turn on the default identity.
    script_reply(bridge.llm_stub, uniq("l7-known-bridge"))

    # Prime: a signed inbound from wa_id to the default send-from identity records the
    # (phone_number_id, wa_id) known-contact marker BEFORE the door acks — the marker is
    # written for every authenticated inbound, ahead of any routing.
    priming = bridge.whatsapp_inbound(phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=wa_id, text=uniq("l7-known-in"))
    prime_resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, priming, port=bridge.stack.port_b)
    assert prime_resp.status_code == 200, prime_resp.text

    # A template to that now-known (still unlisted) contact is admitted — the known-contact
    # lookup keys on the resolved send-from id, which equals the priming inbound's identity.
    async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
        result = await mcp.call_tool(
            "notify_user",
            {
                "message": f"{marker} body",
                "channel": "whatsapp",
                "recipient": wa_id,
                "template": {"name": marker, "language": "en_US"},
            },
        )
    assert "notification sent via 'whatsapp'" in tool_text(result)

    sends = bridge.fake_whatsapp.payloads_matching(marker)
    assert len(sends) == 1
    assert sends[0]["type"] == "template"
    assert sends[0]["to"] == wa_id


_FLOW_ENCRYPTION_PATH = "/api/channels/whatsapp/flow-encryption"


@pytest.mark.needs("kind:channels:whatsapp", "setting:seeded-access-control")
async def test_flow_encryption_registers_the_public_key_for_the_default_number(bridge: BridgeHarness) -> None:
    data = await bridge.api().post(_FLOW_ENCRYPTION_PATH, json={})

    assert data["phone_number_id"] == BRIDGE_WHATSAPP_PHONE_ID
    assert "BEGIN PUBLIC KEY" in data["public_key"]
    assert bridge.fake_whatsapp.public_keys == [
        {
            "token": "e2e-whatsapp-access-token",
            "phone_number_id": BRIDGE_WHATSAPP_PHONE_ID,
            "business_public_key": data["public_key"],
        }
    ]


@pytest.mark.needs("kind:channels:whatsapp", "setting:seeded-access-control")
async def test_flow_encryption_registers_for_a_named_number(bridge: BridgeHarness) -> None:
    other = _fresh_phone_id()

    data = await bridge.api().post(_FLOW_ENCRYPTION_PATH, json={"phone_number_id": other})

    assert data["phone_number_id"] == other
    assert [record["phone_number_id"] for record in bridge.fake_whatsapp.public_keys] == [other]
    assert bridge.fake_whatsapp.public_keys[0]["business_public_key"] == data["public_key"]


@pytest.mark.needs("kind:channels:whatsapp", "setting:seeded-access-control")
async def test_flow_encryption_refuses_a_caller_without_a_key(bridge: BridgeHarness) -> None:
    anon = ApiClient(bridge.stack.origin(bridge.stack.port_b))

    refused = await anon.request_raw("POST", _FLOW_ENCRYPTION_PATH, json={})

    assert refused.status_code == 401, refused.text
    assert refused.json() == {"error": "Authentication required"}
    assert bridge.fake_whatsapp.public_keys == []


@pytest.mark.needs("kind:channels:whatsapp", "setting:seeded-access-control")
async def test_flow_encryption_refuses_a_non_admin_key(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    # The scoped key reaches every route through the path-scope table but is not an
    # administrator, so the admin-only fence refuses it.
    scoped = await bridge.mint_key(user_id=uniq("flow-enc-scoped"), scopes=["e2e-all"])

    refused = await bridge.api(token=scoped).request_raw("POST", _FLOW_ENCRYPTION_PATH, json={})

    assert refused.status_code == 403, refused.text
    assert refused.json() == {"error": "Forbidden"}
    assert bridge.fake_whatsapp.public_keys == []


# --- withdrawing an open form: the pair is released, nothing is said, the next form goes out ---

# How long a withdrawal leg watches the person's outbound after the act, proving no notice is sent.
_QUIET_WINDOW_SECONDS = 5.0


def _withdraw_schema(uniq: Callable[[str], str]) -> dict:
    """A one-field form schema unique to the leg, so its Flow is never a cached one another leg published."""
    return {"type": "object", "properties": {uniq("note").replace("-", "_"): {"type": "string"}}}


def _pending_holder(bridge: BridgeHarness, wa_id: str, phone_number_id: str = BRIDGE_WHATSAPP_PHONE_ID) -> str | None:
    """The interaction id the whatsapp plugin's pending reservation for the pair names, or None."""
    client = redis_lib.Redis.from_url(bridge.stack.resources.redis_url, decode_responses=True)
    try:
        raw = client.get(f"channel:whatsapp:pending:{phone_number_id}:{wa_id}")
    finally:
        client.close()
    return None if raw is None else json.loads(str(raw))["interaction_id"]


async def _assert_no_notice_to(bridge: BridgeHarness, wa_id: str) -> None:
    """Watch the person's outbound for a bounded window and assert no send carries the error notice."""

    async def _notices() -> list[dict]:
        return [r for r in bridge.fake_whatsapp.sent if r["to"] == wa_id and ERROR_ANSWER_TEXT in (r["body"] or "")]

    await wait_absent_async(_notices, window=_QUIET_WINDOW_SECONDS, message="a withdrawn form sent a notice")


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "kind:interactions",
    "helper:whatsapp",
    "setting:seeded-access-control",
    "setting:tool:ask",
    "topology:replicas",
)
async def test_cancel_frees_the_pair_and_the_next_form_is_sent(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    schema = _withdraw_schema(uniq)
    wa_id = _fresh_wa_id()
    question_a = uniq("wd-form-a")
    question_b = uniq("wd-form-b")

    async def ask(question: str) -> object:
        async with bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "channel": "whatsapp",
                    "recipient": wa_id,
                    "answer_format": "form",
                    "schema": schema,
                },
            )
        return result

    task_a = asyncio.create_task(ask(question_a))
    task_b: asyncio.Task | None = None
    try:
        send_a = await wait_whatsapp_send(bridge.fake_whatsapp, question_a)
        interaction_a = send_a["payload"]["interactive"]["action"]["parameters"]["flow_token"]
        assert _pending_holder(bridge, wa_id) == interaction_a

        # The operator withdraws form A through the REST cancel door.
        cancelled = await bridge.api().post(f"/api/interactions/{interaction_a}/cancel")
        assert cancelled == {"interaction_id": interaction_a, "status": "cancelled"}
        # The channel released the pair when the door returned.
        assert _pending_holder(bridge, wa_id) is None

        # The next form to the same person goes out at once: a second Flow send, not a refusal.
        task_b = asyncio.create_task(ask(question_b))
        send_b = await wait_whatsapp_send(bridge.fake_whatsapp, question_b, deadline=20.0)
        assert send_b["to"] == wa_id
        assert send_b["payload"]["interactive"]["type"] == "flow"
        interaction_b = send_b["payload"]["interactive"]["action"]["parameters"]["flow_token"]
        assert interaction_b != interaction_a
        assert _pending_holder(bridge, wa_id) == interaction_b
        await _assert_no_notice_to(bridge, wa_id)
    finally:
        await cancel_and_join(task_a)
        if task_b is not None:
            await cancel_and_join(task_b)


@pytest.mark.needs(
    "kind:channels:whatsapp",
    "kind:interactions",
    "helper:whatsapp",
    "probe-tools",
    "setting:conversations",
    "setting:seeded-access-control",
    "store:redis",
)
async def test_route_cancel_expr_closes_the_form_quietly_and_starts_the_next(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    # A tool route whose target parks a FORM ask to the person who wrote; an ask into the
    # conversation goes out from the route's own number and holds that pair. The ask's ``bridge``
    # mismatch policy hands the person's next free-text message to the route as a turn instead of
    # re-asking the form: its ``cancel_expr`` closes the open form and its ``start_expr`` sends the
    # next one to the same person.
    schema = _withdraw_schema(uniq)
    wa_id = _fresh_wa_id()
    route_identity = _fresh_phone_id()
    exec_key = uniq("wd-route-exec")
    route_name = uniq("wd-route").replace("_", "-")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    start = (
        '{marker: .message, channel: "whatsapp", recipient: .sender, answer_format: "form", '
        f'on_mismatch: "bridge", schema: {json.dumps(schema)}}}'
    )
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool="e2e_tool_target_park",
        execution_key=exec_key,
        channel="whatsapp",
        our_identity=route_identity,
        start_expr=start,
        cancel_expr="if ($parked | length) > 0 then $parked[0].id else null end",
        reply_expr=".result.answer",
    )

    async def write(text: str) -> None:
        inbound = bridge.whatsapp_inbound(phone_number_id=route_identity, wa_id=wa_id, text=text)
        resp = await post_inbound(bridge.stack, WHATSAPP_INBOUND_PATH, inbound, port=bridge.stack.port_b)
        assert resp.status_code == 200, resp.text

    # Turn 1 parks form A to the person.
    first = uniq("wd-route-a")
    await write(first)
    parked_a = await wait_probe_record(bridge, f"tool_target_park:{first}", deadline=20.0)
    interaction_a = parked_a[0]["interaction_id"]
    send_a = await wait_whatsapp_send(bridge.fake_whatsapp, first)
    assert send_a["phone_number_id"] == route_identity
    assert send_a["payload"]["interactive"]["action"]["parameters"]["flow_token"] == interaction_a
    assert _pending_holder(bridge, wa_id, route_identity) == interaction_a

    # Turn 2: the person writes again instead of submitting. The route closes form A and starts form B.
    second = uniq("wd-route-b")
    await write(second)
    parked_b = await wait_probe_record(bridge, f"tool_target_park:{second}", deadline=20.0)
    interaction_b = parked_b[0]["interaction_id"]
    send_b = await wait_whatsapp_send(bridge.fake_whatsapp, second, deadline=20.0)
    assert send_b["to"] == wa_id
    assert send_b["phone_number_id"] == route_identity
    assert send_b["payload"]["interactive"]["action"]["parameters"]["flow_token"] == interaction_b
    # Form A's reservation is gone; the pair now holds form B.
    assert _pending_holder(bridge, wa_id, route_identity) == interaction_b
    # Nothing was said to the person about the closed form: the closing kill ran before form B
    # started, so a notice record would already stand in the thread, and none is ever sent.
    (thread,) = (await bridge.api().get(f"/api/conversations/{route_name}/threads"))["items"]
    transcript = await bridge.api().get(
        f"/api/conversations/{route_name}/transcript?{urlencode({'thread_id': thread['thread_id']})}"
    )
    assert [item for item in transcript["items"] if ERROR_ANSWER_TEXT in (item.get("answer") or "")] == []
    await _assert_no_notice_to(bridge, wa_id)
