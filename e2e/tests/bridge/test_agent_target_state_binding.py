"""A conversation AGENT route whose target config carries a state binding.

The binding attaches a state with no ``subject_expr``, so the record lands under the visitor's
thread. Its injection writes the agent's ``system_message`` (a field of the agent's run-tool input)
from the record before the run; its update writes the run's value (``.``) and the injected input
(``$input``) back to the record after a clean end. The scripted model answers the same whatever its
input, so the injection is observed through the record the update writes, never through the reply.

Legs:

* a plain turn: the reply posts, and the record holds the agent's answer and the injected system
  message — one update;
* a parked turn applies nothing while it is parked; answering the park resumes the run, the resumed
  answer posts to the visitor, and the record then holds the resumed answer — one more update, the
  binding carried from the start to the resume;
* a second answer to the resolved park is refused, and the record is unchanged.

Gated on the module-capable checkpoint Redis, as the agent park/deliver spec: an agent run is
park-capable only on a durable checkpoint provider.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.webchat import WebChatClient

from ._agent_target_park_support import (
    PARK_AGENT,
    PARK_EXPIRY_SECONDS,
    open_agent_target_web_visitor,
    park_agent_target_message,
    park_keys,
)
from ._bridge_support import BridgeHarness
from ._state_record_support import declare_state, record_path, record_writes, wait_record, wait_subjects

pytestmark = [
    pytest.mark.needs(
        "kind:channels:web",
        "kind:identity",
        "probe-tools",
        "helper:llm",
        "setting:agent",
        "setting:checkpoint:redis",
        "setting:conversations",
        "setting:park_agent",
        "setting:router:states",
        "setting:seeded-access-control",
        "store:redis",
        "topology:replicas",
    ),
    pytest.mark.backendless,
    pytest.mark.skipif(
        HarnessSettings().is_real("llm"),
        reason="scripted llm_stub is the 'llm' mock leg; the real leg runs under TAI_E2E_REAL",
    ),
]

# The system message the injection writes while the record holds no ``note``.
_DEFAULT_NOTE = "e2e binding note"
_INJECTION_JQ = f'{{content: (.note // "{_DEFAULT_NOTE}")}}'
_UPDATE_JQ = (
    '[{op: "set", path: ["last"], value: .}, {op: "set", path: ["seen_note"], value: $input.system_message.content}]'
)
_PROPERTIES = {"note": {"type": "string"}, "last": {"type": "string"}, "seen_note": {"type": "string"}}


def _binding(state: str) -> dict[str, object]:
    return {
        "states": [
            {
                "state": state,
                "input_injections": [{"jq": {"content": _INJECTION_JQ}, "into": "system_message"}],
                "updates": [{"jq": {"content": _UPDATE_JQ}}],
            }
        ]
    }


async def _reply(web: WebChatClient, answer: str) -> None:
    delivered = await web.frames(
        until=lambda event, data: event == "chat.message" and data["direction"] == "out" and answer in data["text"],
        deadline=60.0,
    )
    out_texts = [data["text"] for event, data in delivered if event == "chat.message" and data["direction"] == "out"]
    assert any(text.strip() == answer for text in out_texts), f"the reply was not {answer!r}, saw {out_texts!r}"


async def test_agent_route_binding_applies_once_per_clean_end_and_holds_through_a_park(
    agent_route_bridge: BridgeHarness, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    bridge = agent_route_bridge
    api = bridge.api()
    state = uniq("agent_binding_status")
    await declare_state(api, state, "thread", _PROPERTIES)
    # An agent target's config accepts a state binding and reads it back.
    await bridge.set_target_config(target_kind="agent", target_name=PARK_AGENT, state_binding=_binding(state))
    saved = await api.get(f"/api/conversation-configs/agent/{PARK_AGENT}")
    assert saved["state_binding"]["states"][0]["state"] == state

    plain_answer = uniq("ab-plain")
    resumed_answer = uniq("ab-resumed")
    llm_stub.script(
        [
            {"content": plain_answer},
            {
                "tool_call": {
                    "name": "e2e_agent_async_ask",
                    "arguments": {"question": uniq("ab-q"), "expiry_seconds": PARK_EXPIRY_SECONDS},
                }
            },
            {"content": resumed_answer},
        ]
    )

    web = await open_agent_target_web_visitor(bridge, uniq, "abind")

    # A plain turn: the reply posts and the update writes the run's answer and the injected input.
    assert (await web.send(uniq("ab-msg"))).status_code == 200
    await _reply(web, plain_answer)
    subject = (await wait_subjects(api, state, 1))[0]["subject"]
    assert subject["kind"] == "thread"
    path = record_path(state, subject)
    plain = await wait_record(
        api, path, lambda record: record["data"].get("last") == plain_answer, "the plain turn's update never landed"
    )
    assert plain["data"]["seen_note"] == _DEFAULT_NOTE
    assert len(await record_writes(api, path)) == 1

    # A parked turn applies nothing while it is parked.
    interaction_id = await park_agent_target_message(bridge, web, uniq("ab-park"), park_keys(bridge))
    parked = await api.get(path)
    assert parked["data"] == plain["data"]
    assert parked["seq"] == plain["seq"]

    # The answer resumes the run: the resumed answer posts, and the binding carried from the start
    # applies its update once over the resumed value.
    answered = await bridge.api(port=bridge.stack.port_a).post(
        f"/api/interactions/{interaction_id}/answer", json={"answer": "resume-me"}
    )
    assert answered["status"] == "answered"
    await _reply(web, resumed_answer)
    resumed = await wait_record(
        api, path, lambda record: record["data"].get("last") == resumed_answer, "the resumed run's update never landed"
    )
    assert resumed["data"]["seen_note"] == _DEFAULT_NOTE
    assert len(await record_writes(api, path)) == 2

    # The resolved park refuses a second answer, and the record is unchanged.
    late = await bridge.api(port=bridge.stack.port_a).request_raw(
        "POST", f"/api/interactions/{interaction_id}/answer", json={"answer": "resume-me"}
    )
    assert late.status_code == 409, late.text
    after = await api.get(path)
    assert after["seq"] == resumed["seq"]
    assert len(await record_writes(api, path)) == 2
