"""A stop of a ``claude_code`` turn on the holder's side, its engine and Claude Code real and its model scripted: the
stop's ``interrupt`` reaching Claude Code while its model answers and the turn ended stopped with no ``error`` for its
aborted result, a prompt queued behind it running as the next turn, a question the turn asked withdrawn, and a turn of
the engine's own stopped as a platform turn is."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event, events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for_async

from ._claude_support import (
    BASH_ALLOWED,
    DONE,
    SCRIPTED_LEG,
    asked_texts,
    claude_session,
    error_codes,
    kind_events,
    model_held,
    sent_turn,
    signed_in,
    tool_call,
    turn_ended,
    turn_started,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]


async def test_a_turn_stopped_while_its_model_answers_ends_stopped_with_no_final(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE])
    llm_stub.hold()
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    number = await sent_turn(api, session_id, "hello")
    await model_held(llm_stub)
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}

    ended = await turn_ended(api, session_id, number)
    llm_stub.release()
    assert ended["data"]["stopped"] is True
    assert "cause" not in ended["data"]
    logged = await kind_events(api, session_id, number)
    assert "message.final" not in [name for name, _ in logged]
    assert await error_codes(api, session_id, number) == []
    assert logged[-1] == ("usage", {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_prompt_queued_behind_a_stopped_turn_runs_as_the_next_turn(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE, DONE])
    llm_stub.hold()
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    first = await sent_turn(api, session_id, "first")
    await model_held(llm_stub)
    queued = await api.post(f"/api/sessions/{session_id}/input", json={"text": "queued"})
    assert queued["turn"] is None
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": first}

    assert (await turn_ended(api, session_id, first))["data"]["stopped"] is True
    assert await error_codes(api, session_id, first) == []
    llm_stub.release()
    assert (await turn_ended(api, session_id, first + 1))["data"]["stopped"] is False
    stopped, ran = llm_stub.message_turns
    assert "first" in asked_texts(stopped)
    assert "queued" in asked_texts(ran)[-1]
    await close(api, session_id)


async def test_a_stop_while_the_turn_asks_withdraws_the_question(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    region = {
        "question": "Which region?",
        "header": "Region",
        "options": [{"label": "eu", "description": "Europe"}, {"label": "us", "description": "America"}],
        "multiSelect": False,
    }
    llm_stub.script([tool_call("AskUserQuestion", questions=[region]), DONE])
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    number = await sent_turn(api, session_id, "ask me")
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    await state(api, session_id, "waiting")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}

    assert (await turn_ended(api, session_id, number))["data"]["stopped"] is True
    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "stopped"}
    assert await error_codes(api, session_id, number) == []
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_turn_of_the_engine_s_own_is_stopped_as_a_platform_turn_is(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    background = tool_call("Bash", command="sleep 8", run_in_background=True, description="Wait")
    # The turn the task's end begins runs a command that outlasts the stop.
    llm_stub.script(
        [background, DONE, tool_call("Bash", command="timeout 60 tail -f /dev/null", description="Wait"), DONE]
    )
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=True, kind_settings=BASH_ALLOWED)
    number = await sent_turn(api, session_id, "wait in the background")
    await turn_ended(api, session_id, number)

    own = number + 1
    started = await turn_started(api, session_id, own)
    assert started["data"]["origin"]["source"] == "engine"

    async def own_command_runs() -> bool:
        return any(frame["turn"] == own for frame in await events_named(api, session_id, "tool.call"))

    await wait_for_async(own_command_runs, deadline=SESSION_DEADLINE, message=f"turn {own} never ran its command")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": own}

    assert (await turn_ended(api, session_id, own))["data"]["stopped"] is True
    assert await error_codes(api, session_id, own) == []
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_turn_stopped_at_once_after_its_input_ends_stopped_with_no_final(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    # The stop reaches the engine while Claude Code connects or holds the prompt queued, or once it asks its model.
    llm_stub.script([DONE, DONE])
    llm_stub.hold()
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    number = await sent_turn(api, session_id, "hello")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}

    ended = await turn_ended(api, session_id, number)
    llm_stub.release()
    assert ended["data"]["stopped"] is True
    assert "message.final" not in [name for name, _ in await kind_events(api, session_id, number)]
    assert await error_codes(api, session_id, number) == []
    await state(api, session_id, "idle")
    assert (await turn_ended(api, session_id, await sent_turn(api, session_id, "again")))["data"]["stopped"] is False
    await close(api, session_id)
