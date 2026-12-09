"""A conversation TOOL route whose target config carries a state binding.

The binding attaches a state with no ``subject_expr``, so the turn's record lands under the
participant's thread (the state's declared kind, from the ambient conversation context). Its
injection writes the tool's ``payload`` from the record and the run input before the dispatch; its
update writes the tool's result back to the record after it. Two turns on one thread show both
directions: the second turn's reply carries what the first turn's update wrote.

The binding is saved through the per-target conversation config door, and the record is read back
through the platform's own ``/api/states`` doors.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.webchat import WebChatClient

from ._bridge_support import BridgeHarness
from ._state_record_support import declare_state, record_path, record_writes, wait_record, wait_subjects

# A tool target dispatches directly — no scripted-LLM turn runs, so the 'llm' seam is unused.
pytestmark = pytest.mark.needs(
    "kind:channels:web",
    "kind:identity",
    "probe-tools",
    "setting:conversations",
    "setting:router:states",
    "setting:seeded-access-control",
    "store:redis",
)

_ECHO_TOOL = "e2e_echo"

# The injection prefixes the turn's payload with the record's ``last`` ("none" before any write); the
# update stores the tool's result (``.``) as ``last``.
_INJECTION_JQ = r'"\(.last // "none")|\($input.payload)"'
_UPDATE_JQ = '[{op: "set", path: ["last"], value: .}]'


def _binding(state: str) -> dict[str, object]:
    return {
        "states": [
            {
                "state": state,
                "input_injections": [{"jq": {"content": _INJECTION_JQ}, "into": "payload"}],
                "updates": [{"jq": {"content": _UPDATE_JQ}}],
            }
        ]
    }


async def _reply(web: WebChatClient, expected: str) -> None:
    delivered = await web.frames(
        until=lambda event, data: event == "chat.message" and data["direction"] == "out" and data["text"] == expected,
        deadline=30.0,
    )
    out_texts = [data["text"] for event, data in delivered if event == "chat.message" and data["direction"] == "out"]
    assert expected in out_texts, f"the turn's reply was not {expected!r}, saw {out_texts!r}"


async def test_tool_route_binding_injects_from_the_record_and_updates_it_from_the_result(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    api = bridge.api()
    state = uniq("tool_binding_status")
    await declare_state(api, state, "thread", {"last": {"type": "string"}})

    identity = uniq("tb-site").replace("_", "-")
    route_name = uniq("tb-route").replace("_", "-")
    execution_key = uniq("tb-exec")
    await bridge.mint_key(user_id=execution_key, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=_ECHO_TOOL,
        execution_key=execution_key,
        channel="web",
        our_identity=identity,
        start_expr="{payload: .message}",
    )
    await bridge.set_target_config(target_kind="tool", target_name=_ECHO_TOOL, state_binding=_binding(state))
    saved = await api.get(f"/api/conversation-configs/tool/{_ECHO_TOOL}")
    assert saved["state_binding"]["states"][0]["state"] == state

    base_url = bridge.stack.origin(bridge.stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=bridge.stack.resources.redis_url)
    assert page.status_code == 200, page.text

    # Turn 1: no record yet, so the injection prefixes "none"; the update stores the echoed payload.
    first = uniq("tb-first")
    assert (await web.send(first)).status_code == 200
    first_value = f"none|{first}"
    await _reply(web, first_value)

    subject = (await wait_subjects(api, state, 1))[0]["subject"]
    # The binding named no subject: the record keys on the participant's thread.
    assert subject["kind"] == "thread"
    path = record_path(state, subject)
    await wait_record(
        api, path, lambda record: record["data"].get("last") == first_value, "turn 1's update never landed"
    )

    # Turn 2: the injection reads what turn 1's update wrote.
    second = uniq("tb-second")
    assert (await web.send(second)).status_code == 200
    second_value = f"{first_value}|{second}"
    await _reply(web, second_value)
    await wait_record(
        api, path, lambda record: record["data"].get("last") == second_value, "turn 2's update never landed"
    )
    assert len(await record_writes(api, path)) == 2, "each turn applies its binding's updates exactly once"
