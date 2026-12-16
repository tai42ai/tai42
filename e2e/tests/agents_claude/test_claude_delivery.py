"""The delivery of a ``claude_code`` engine's frames on the holder's side, its engine and Claude Code real and its model
scripted: a turn going on across a take-over with its answer handed once, a mid-turn result's figures presented again to
the next holder and summed once, a relay that ends at the kind's own output bound followed by the next with every frame
written once in order, and a frame past the frame bound read whole from its file."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any, Final

import pytest

from tai42_e2e.claude_code_queue import queued_count
from tai42_e2e.engine_home_files import transcripts
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import SESSION_DEADLINE, TAKE_OVER_DEADLINE, close, event, events_named, state
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for

from ._claude_conversation import backgrounded
from ._claude_support import (
    BASH_ALLOWED,
    TAKE_OVER_CASE_TIMEOUT,
    ask_kept,
    claude_session,
    engine_home,
    kind_events,
    lose_the_holder_for_good,
    model_held,
    ran_turn,
    sent_turn,
    signed_in,
    told_results,
    tool_call,
    turn_ended,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: The model's reply that asks the person whether to go on, answered ``yes`` as ``q1``.
_ASKS_TO_GO_ON: Final = tool_call(
    "AskUserQuestion",
    questions=[
        {
            "question": "Go on?",
            "header": "Go on",
            "options": [{"label": "yes", "description": "Go on"}, {"label": "no", "description": "Stop"}],
            "multiSelect": False,
        }
    ],
)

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
@pytest.mark.needs("topology:replicas", "process:restart", "mutable")
async def test_a_turn_across_a_take_over_hands_its_answer_once(
    takeover_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script(
        [
            {**_ASKS_TO_GO_ON, "usage": {"input_tokens": 10, "output_tokens": 2}},
            {"content": "done", "usage": {"input_tokens": 5, "output_tokens": 1}},
        ]
    )
    api = await signed_in(takeover_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=True)
    number = await sent_turn(api, session_id, "go")
    api = await _answered_by_the_next_holder(takeover_stack, api, session_id)

    ended = await turn_ended(api, session_id, number, deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is False
    _, after = llm_stub.message_turns
    ((text, is_error),) = told_results(after)
    assert ("yes" in text, is_error) == (True, False)
    logged = await kind_events(api, session_id, number)
    assert [name for name, _ in logged] == ["tool.call", "tool.result", "message.final", "usage"]
    (_, final), (_, usage) = logged[-2:]
    assert final == {"text": "done", "structured": None}
    assert (usage["input_tokens"], usage["output_tokens"]) == (15, 3)
    assert len(await events_named(api, session_id, "turn.ended")) == 1
    await close(api, session_id)


@pytest.mark.timeout(TAKE_OVER_CASE_TIMEOUT)
@pytest.mark.needs("topology:replicas", "process:restart", "mutable")
async def test_a_mid_turn_result_s_figures_presented_again_to_the_next_holder_are_summed_once(
    takeover_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = await signed_in(takeover_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=True, kind_settings=BASH_ALLOWED)
    noted = {"content": "noted", "usage": {"input_tokens": 10, "output_tokens": 2}}
    asks = {**_ASKS_TO_GO_ON, "usage": {"input_tokens": 5, "output_tokens": 1}}
    done = {"content": "done", "usage": {"input_tokens": 3, "output_tokens": 1}}
    go = await backgrounded(takeover_stack, api, llm_stub, session_id, noted, asks, done)
    # The turn Claude Code begins at the task's end holds its model until the turn of ``two`` waits in its queue: a
    # reply with no tool call takes in no queued prompt, so that turn's result is a result in the middle of ``two``.
    llm_stub.hold()
    go.touch()
    await model_held(llm_stub)
    home = engine_home(takeover_stack, session_id)
    queued = queued_count(transcripts(home))
    number = await sent_turn(api, session_id, "two")
    wait_for(
        lambda: queued_count(transcripts(home)) > queued,
        deadline=SESSION_DEADLINE,
        message=f"Claude Code of {session_id} never queued the turn of two",
    )
    llm_stub.release()
    api = await _answered_by_the_next_holder(takeover_stack, api, session_id)

    await turn_ended(api, session_id, number, deadline=TAKE_OVER_DEADLINE)
    logged = await kind_events(api, session_id, number)
    assert [name for name, _ in logged] == ["message.final", "tool.call", "tool.result", "message.final", "usage"]
    assert logged[0][1] == {"text": "noted", "structured": None}
    _, usage = logged[-1]
    assert (usage["input_tokens"], usage["output_tokens"]) == (10 + 5 + 3, 2 + 1 + 1)
    assert [frame["turn"] for frame in await events_named(api, session_id, "turn.ended")] == [number - 1, number]
    await close(api, session_id)


async def _answered_by_the_next_holder(stack: TaiStack, api: ApiClient, session_id: str) -> ApiClient:
    """Lose the holder of ``session_id`` for good once the model's question is kept, and answer it ``yes`` through
    the other replica; the person's client there."""
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    await ask_kept(api, ask_id)
    api = lose_the_holder_for_good(stack, api)
    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": {"q1": "yes"}})
    return api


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
