"""A CONVERSATION agent-target route whose AGENT ASYNC-PARKS, is answered out of band, and whose
resumed answer is delivered back into the originating web transcript.

The AGENT-direction mirror of ``test_tool_target_park_deliver``. Both directions of the unified
park-completion binding now have an end-to-end pin, and they exercise DIFFERENT resumers:

* the tool direction's resumer is the parking tool's own continuation, which calls
  ``deliver_tool_completion``;
* this one's resumer is the AGENTS PLUGIN's park driver. Nothing in this spec fires the delivery
  tool — ``agent_resume`` does, from the completion binding the conversation door pinned around
  the agent turn, with the payload the contract pins
  (``{**bound_context, result, completion_id, status}``).

That last point is the whole reason this spec exists. The two packages agree on that payload
across a release boundary, and neither package's own suite can see the pair: an agents plugin that
fires a differently-shaped payload, or a skeleton delivery tool that cannot accept the one it
fires, produces exactly this — a turn that parks, resumes, and silently never delivers, its park
entry retried until it is dropped. Only a spec running the real driver against the real delivery
tool catches it.

Legs:

* a visitor's message parks the agent turn SILENTLY (no synchronous reply, the interaction is
  persisted) — the same silent-turn barrier the tool-target mirror asserts;
* answering the park out of band fires ``agent_resume``, whose completion handoff delivers the
  resumed FINAL ANSWER into the visitor's transcript, where a reconnect replays it;
* the parked tool's ask ran exactly once (the resume substitutes the answer, never re-runs it),
  and the answer is posted exactly once.

There is deliberately no non-success arm here, unlike the tool mirror. The agents driver fires the
completion from its clean-terminal branch ALONE — an errored drive is retried rather than
converted into a failed delivery, because a failure fired under the super-step's stable completion
id would dedupe away the retry's eventual success. There is therefore no agent-direction
non-success fire to assert.

Gated on the module-capable checkpoint Redis: an agent run is park-capable only on a durable
checkpoint provider, so this leg cannot run on the memory-provider bridge profile.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.settings import HarnessSettings

from ._agent_target_park_support import (
    ASK_RECORD_PREFIX,
    PARK_EXPIRY_SECONDS,
    open_agent_target_web_visitor,
    park_agent_target_message,
    park_keys,
)
from ._bridge_support import BridgeHarness

# The stack runs no backend worker (every moving part of this leg is in-process), so the module
# is backendless: under a non-default backend variant it would re-run identical work. The scripted
# llm_stub is the LLM MOCK leg — the real-provider leg runs under TAI_E2E_REAL.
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


async def test_agent_target_park_delivers_its_resumed_answer_back_to_the_conversation(
    agent_route_bridge: BridgeHarness, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    bridge = agent_route_bridge
    answer = uniq("atdeliver-ans")
    # Turn 1 parks the run on the async ask; the RESUMED turn produces the final answer the
    # completion handoff delivers. (The suite's autouse fixture already reset the stub.)
    llm_stub.script(
        [
            {
                "tool_call": {
                    "name": "e2e_agent_async_ask",
                    "arguments": {"question": uniq("atdeliver-q"), "expiry_seconds": PARK_EXPIRY_SECONDS},
                }
            },
            {"content": answer},
        ]
    )

    web = await open_agent_target_web_visitor(bridge, uniq, "atdeliver")
    before = park_keys(bridge)
    marker = uniq("atdeliver-msg")
    interaction_id = await park_agent_target_message(bridge, web, marker, before)

    # Answer the park out of band through replica A's interactions door. That door claims the
    # answer and fires the AGENTS PLUGIN's ``agent_resume``, which drives the parked graph to its
    # final answer and hands it to ``conversation_deliver`` — the payload contract under test.
    answered = await bridge.api(port=bridge.stack.port_a).post(
        f"/api/interactions/{interaction_id}/answer", json={"answer": "resume-me"}
    )
    assert answered["status"] == "answered"

    # The resumed FINAL ANSWER — the agent's own text, not a raw envelope — is delivered back into
    # the visitor's transcript.
    delivered = await web.frames(
        until=lambda event, data: event == "chat.message" and data["direction"] == "out" and answer in data["text"],
        deadline=60.0,
    )
    out_texts = [data["text"] for event, data in delivered if event == "chat.message" and data["direction"] == "out"]
    # EQUALITY, not containment: the delivered message is the agent's own final text and nothing
    # else. A raw completion envelope (or a serialized result dict) would still CONTAIN the answer
    # while being the exact regression this spec exists to catch.
    assert any(text.strip() == answer for text in out_texts), (
        f"the resumed answer was not delivered as the agent's own text, saw {out_texts!r}"
    )

    # The parked tool's ask ran EXACTLY ONCE — the resume substituted the answer, never re-ran it.
    assert len(bridge.stack.records(f"{ASK_RECORD_PREFIX}{interaction_id}")) == 1

    # The park resolved exactly once: a second answer through the door is refused, and the
    # transcript still holds ONE copy of the delivered answer.
    late = await bridge.api(port=bridge.stack.port_a).request_raw(
        "POST", f"/api/interactions/{interaction_id}/answer", json={"answer": "resume-me"}
    )
    assert late.status_code == 409, late.text

    replay = await web.frames()
    delivered_replies = [
        data["text"]
        for event, data in replay
        if event == "chat.message" and data["direction"] == "out" and data["text"].strip() == answer
    ]
    assert len(delivered_replies) == 1, f"the resumed answer was posted more than once: {delivered_replies!r}"
