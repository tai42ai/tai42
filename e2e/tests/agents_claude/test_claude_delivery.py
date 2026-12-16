"""The delivery of a ``claude_code`` engine's frames on the holder's side, its engine and Claude Code real and its model
scripted: a turn at a take-over lost with the fake sandbox's compute, which ends with the worker that holds it, its
question withdrawn and nothing of it handed, a relay that ends at the kind's own output bound followed by the next with
every frame written once in order, and a frame past the frame bound read whole from its file. A turn going on across
a take-over, its answer handed once and its figures summed once, needs a compute that outlives its holder, which no
host-process provider has."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import close, event, events_named, lose_the_holder, state
from tai42_e2e.stack import TaiStack

from ._claude_support import (
    BASH_ALLOWED,
    TAKE_OVER_CASE_TIMEOUT,
    claude_session,
    kind_events,
    lost_with_its_compute,
    ran_turn,
    sent_turn,
    signed_in,
    tool_call,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: The kind's bounds of one relay's output and of one frame, small enough for a turn to pass them.
_RELAY_OUTPUT_BYTES = 16384
_FRAME_MAX_BYTES = 4096


@pytest.fixture
def small_relay_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack whose relays end at ``_RELAY_OUTPUT_BYTES`` and whose frames spill past ``_FRAME_MAX_BYTES``."""
    settings = {
        "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES": str(_RELAY_OUTPUT_BYTES),
        "TAI_AGENTS_CLAUDE_FRAME_MAX_BYTES": str(_FRAME_MAX_BYTES),
    }
    with deployment_settings(claude_agent_stack, settings):
        yield claude_agent_stack


@pytest.mark.timeout(TAKE_OVER_CASE_TIMEOUT)
@pytest.mark.needs("process:restart", "mutable")
async def test_a_turn_at_a_take_over_is_lost_with_the_compute_and_hands_nothing(
    takeover_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    question = {
        "question": "Go on?",
        "header": "Go on",
        "options": [{"label": "yes", "description": "Go on"}, {"label": "no", "description": "Stop"}],
        "multiSelect": False,
    }
    asks = tool_call("AskUserQuestion", questions=[question])
    llm_stub.script(
        [
            {**asks, "usage": {"input_tokens": 10, "output_tokens": 2}},
            {"content": "done", "usage": {"input_tokens": 5, "output_tokens": 1}},
        ]
    )
    api = await signed_in(takeover_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=True)
    number = await sent_turn(api, session_id, "go")
    raised = await event(api, session_id, "ask")
    lose_the_holder(takeover_stack)

    await lost_with_its_compute(api, session_id, number, llm_stub)
    withdrawn = [frame["data"] for frame in await events_named(api, session_id, "ask.withdrawn")]
    assert withdrawn == [{"ask_id": raised["data"]["ask_id"], "cause": "worker lost"}]
    assert "message.final" not in [name for name, _ in await kind_events(api, session_id, number)]
    assert (await events_named(api, session_id, "turn.ended"))[0]["turn"] == number
    assert len(await events_named(api, session_id, "ask")) == 1
    await close(api, session_id)


def _printing(count: int, size: int) -> dict[str, Any]:
    """The model's reply that runs ``count`` commands at once, the ``n``-th printing ``size`` digits ``n``."""
    calls = [
        tool_call("Bash", command=f"printf '{n}%.0s' $(seq {size})", description=f"Print {n}")["tool_call"]
        for n in range(count)
    ]
    return {"tool_calls": calls}


@pytest.mark.needs("process:restart", "mutable")
async def test_a_relay_ended_at_the_kind_s_bound_is_followed_by_the_next_and_each_frame_is_written_once(
    small_relay_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([_printing(10, 3000), {"content": "printed"}])
    api, session_id, number = await ran_turn(small_relay_stack, uniq, kind_settings=BASH_ALLOWED)

    events = await kind_events(api, session_id, number)
    names = [name for name, _ in events]
    assert (names.count("tool.call"), names.count("tool.result"), names[-2:]) == (10, 10, ["message.final", "usage"])
    call_ids = [data["call_id"] for name, data in events if name == "tool.result"]
    assert len(set(call_ids)) == 10
    results = sorted(data["result"] for name, data in events if name == "tool.result")
    assert results == sorted(str(n) * 3000 for n in range(10))
    assert "error" not in names
    await state(api, session_id, "idle")
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_frame_past_the_frame_bound_is_read_whole(
    small_relay_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    text = "acme " * (2 * _FRAME_MAX_BYTES)
    llm_stub.script([{"content": text}])
    api, session_id, number = await ran_turn(small_relay_stack, uniq)

    assert (await kind_events(api, session_id, number))[0] == ("message.final", {"text": text, "structured": None})
    await close(api, session_id)
