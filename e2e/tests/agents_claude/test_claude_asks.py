"""The engine's questions to a ``claude_code`` session's person, on the holder's side, its engine and Claude Code real
and its model scripted: each raised as the session's ask with what its frame carries and the platform's id handed
back, its end — an answer, a withdrawal, the expiry — reaching the model as the tool's result, a background agent's
ask raised through its work, and an ask pending when its holder's worker is lost withdrawn with the turn, the fake
sandbox's compute ending with the worker that holds it. An answer the engine holds no question for, inside a turn and
between turns, is a state only the scripted engine reaches; an ask the engine raised before a take-over matched by its
frame needs a compute that outlives its holder, which no host-process provider has."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.pending_asks import pending_ids
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    close,
    event,
    event_names,
    events_named,
    lose_the_holder,
    state,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

from ._claude_support import (
    DONE,
    TAKE_OVER_CASE_TIMEOUT,
    claude_session,
    kind_events,
    lost_with_its_compute,
    played,
    playing,
    sent_turn,
    signed_in,
    told_results,
    tool_call,
    turn_ended,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


def _choice(labels: list[str]) -> dict[str, Any]:
    return {"type": "string", "enum": labels}


def _form(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


_REGION = {
    "question": "Which region?",
    "header": "Region",
    "options": [{"label": "eu", "description": "Europe"}, {"label": "us", "description": "America"}],
    "multiSelect": False,
}
_ASK_REGION = tool_call("AskUserQuestion", questions=[_REGION])
_REGION_FORM = _form(
    {"q1": {**_choice(["eu", "us"]), "title": "Which region?", "description": "eu: Europe\nus: America"}}, ["q1"]
)

#: The engine's question, its plan's approval and a tool's permission prompt: the template's settings, the model's
#: reply that asks, the question's text as it begins, its form, a person's answer, and what the model is told of it.
_ASKS: dict[str, tuple[dict[str, Any], dict[str, Any], str, dict[str, Any], dict[str, Any], tuple[str, bool]]] = {
    "question": ({}, _ASK_REGION, "Which region?", _REGION_FORM, {"q1": "eu"}, ('"Which region?"="eu"', False)),
    "plan approval": (
        {"permission_mode": "plan"},
        tool_call("ExitPlanMode"),
        "The agent asks to leave plan mode and start the work, but has written no plan.",
        _form({"decision": _choice(["approve", "revise"]), "feedback": {"type": "string"}}, ["decision"]),
        {"decision": "revise", "feedback": "smaller steps"},
        ("smaller steps", True),
    ),
    "permission prompt": (
        {},
        tool_call("Bash", command="rm -rf build"),
        'Bash\n{\n  "command": "rm -rf build"\n}',
        _form({"decision": _choice(["allow", "deny"])}, ["decision"]),
        {"decision": "deny"},
        ("the person denied Bash", True),
    ),
}


async def _asking(
    stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], asks: dict[str, Any], **fields: Any
) -> tuple[Any, str, int, dict[str, Any]]:
    """A person's session whose model asks by ``asks`` in its first turn: the person's client, the session's id, the
    turn's number and the ``ask`` event."""
    llm_stub.script([asks, DONE])
    api = await signed_in(stack, uniq)
    session_id = await claude_session(api, uniq, **fields)
    number = await sent_turn(api, session_id, "go")
    return api, session_id, number, await event(api, session_id, "ask")


def _told(llm_stub: LlmStub) -> tuple[str, bool]:
    """What the model was told of the tool call its first reply made."""
    _, after = llm_stub.message_turns
    (told,) = told_results(after)
    return told


@pytest.mark.parametrize("asked", list(_ASKS))
async def test_the_engine_s_ask_waits_for_the_person_and_their_answer_reaches_the_model(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], asked: str
) -> None:
    settings, asks, question, schema, answer, told = _ASKS[asked]
    api, session_id, number, raised = await _asking(claude_agent_stack, llm_stub, uniq, asks, kind_settings=settings)
    assert raised["turn"] == number
    assert raised["data"]["question"].startswith(question)
    assert (raised["data"]["answer_format"], raised["data"]["schema"]) == ("form", schema)
    assert raised["data"]["on_expiry"] == "resume"
    assert raised["frame_id"]
    await state(api, session_id, "waiting")
    await api.post(f"/api/interactions/{raised['data']['ask_id']}/answer", json={"answer": answer})

    await turn_ended(api, session_id, number)
    text, is_error = _told(llm_stub)
    assert told[0] in text
    assert is_error is told[1]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_question_the_person_cancels_reaches_the_model_withdrawn_with_its_cause(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id, number, raised = await _asking(claude_agent_stack, llm_stub, uniq, _ASK_REGION)
    ask_id = raised["data"]["ask_id"]
    await api.post(f"/api/interactions/{ask_id}/cancel")

    await turn_ended(api, session_id, number)
    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "cancelled"}
    assert _told(llm_stub) == ("the question was withdrawn (cancelled)", True)
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_question_nobody_answers_reaches_the_model_expired_and_its_turn_goes_on(
    short_ask_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id, number, raised = await _asking(short_ask_stack, llm_stub, uniq, _ASK_REGION)

    expired = await event(api, session_id, "ask.expired", deadline=SESSION_DEADLINE * 2)
    assert expired["data"] == {"ask_id": raised["data"]["ask_id"], "on_expiry": "resume"}
    ended = await turn_ended(api, session_id, number)
    assert ended["data"]["stopped"] is False
    assert _told(llm_stub) == ("nobody answered before the question expired", True)
    await close(api, session_id)


async def test_a_background_agent_s_ask_is_raised_through_its_work_and_its_answer_reaches_its_model(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    prompt = "Review the change"
    agent = tool_call(
        "Agent", description="Review", prompt=prompt, subagent_type="general-purpose", run_in_background=True
    )
    llm_stub.script([agent, DONE, DONE])
    llm_stub.script_agent(prompt, [tool_call("Bash", command="rm -rf build"), {"content": "reviewed"}])
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq, keep_running=True)
    number = await sent_turn(api, session_id, "review it in the background")
    started = await event(api, session_id, "background.started")
    raised = await event(api, session_id, "ask")
    assert (raised["turn"], raised["work_id"]) == (number, started["data"]["work_id"])
    await api.post(f"/api/interactions/{raised['data']['ask_id']}/answer", json={"answer": {"decision": "deny"}})

    finished = await event(api, session_id, "background.finished")
    assert (finished["turn"], finished["work_id"]) == (number, started["data"]["work_id"])
    assert any("the person denied Bash" in json.dumps(request["messages"]) for request in llm_stub.message_turns)
    await close(api, session_id)


@pytest.mark.timeout(TAKE_OVER_CASE_TIMEOUT)
@pytest.mark.needs("process:restart", "mutable")
async def test_an_ask_pending_at_a_take_over_is_withdrawn_with_its_turn_lost_with_the_compute(
    takeover_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    _, asks, _, _, _, _ = _ASKS["question"]
    api, session_id, number, raised = await _asking(takeover_stack, llm_stub, uniq, asks)
    ask_id = raised["data"]["ask_id"]

    async def persisted() -> bool:
        return ask_id in await pending_ids(api)

    await wait_for_async(persisted, deadline=SESSION_DEADLINE, message=f"ask {ask_id} was never persisted")
    lose_the_holder(takeover_stack)

    await lost_with_its_compute(api, session_id, number, llm_stub)
    withdrawn = [frame["data"] for frame in await events_named(api, session_id, "ask.withdrawn")]
    assert withdrawn == [{"ask_id": ask_id, "cause": "worker lost"}]
    assert len(await events_named(api, session_id, "ask")) == 1
    await close(api, session_id)


async def test_an_answer_the_engine_holds_no_question_for_is_the_turn_s_error_inside_a_turn(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    unknown = {"code": "unknown_ask", "message": "the engine holds no question ask-acme"}
    number = await played(api, session_id, [{"event": "error", "data": unknown}])

    assert (await kind_events(api, session_id, number))[0] == ("error", unknown)
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_an_answer_the_engine_holds_no_question_for_between_turns_fails_the_session_with_its_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    message = "the engine holds no question ask-acme"
    await played(api, session_id, after=[{"fail": "unknown_ask", "message": message}])

    failed = await event(api, session_id, "session.failed")
    assert (failed["turn"], failed["data"]) == (0, {"code": "unknown_ask", "message": message})
    await state(api, session_id, "failed", compute="none")
    assert "error" not in await event_names(api, session_id)
    await close(api, session_id)
