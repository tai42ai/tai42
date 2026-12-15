"""The engine's questions to a ``claude_code`` session's person, on the holder's side: each raised as the session's
ask with what its frame carries and the platform's id handed back, its end — an answer, a withdrawal, the expiry —
handed to the engine, a background agent's ask raised through its work, an ask the engine raised before a take-over
matched by its frame and never raised again, and the engine's report of an answer it holds no question for."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    TAKE_OVER_DEADLINE,
    close,
    event,
    event_names,
    events_named,
    lose_the_holder,
    state,
)
from tai42_e2e.stack import TaiStack

from ._claude_support import engine_home, kind_events, played, playing, sent_turn, steps, turn_ended, written_down

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


def _choice(labels: list[str]) -> dict[str, Any]:
    return {"type": "string", "enum": labels}


def _form(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


#: The engine's question, its plan's approval and a tool's permission prompt, each with an answer a person gives.
_ASKS = {
    "question": (
        "Which region?",
        _form(
            {"q1": {**_choice(["eu", "us"]), "title": "Which region?", "description": "eu: Europe\nus: America"}},
            ["q1"],
        ),
        {"q1": "eu"},
    ),
    "plan approval": (
        "The agent asks to leave plan mode and start the work, but has written no plan.",
        _form({"decision": _choice(["approve", "revise"]), "feedback": {"type": "string"}}, ["decision"]),
        {"decision": "revise", "feedback": "smaller steps"},
    ),
    "permission prompt": (
        'Bash\n{\n  "command": "rm -rf build"\n}\nReason: the command writes outside the workspace',
        _form({"decision": _choice(["allow", "deny"])}, ["decision"]),
        {"decision": "deny"},
    ),
}


def _form_ask(question: str, schema: dict[str, Any], **step: Any) -> dict[str, Any]:
    return {"ask": question, "answer_format": "form", "schema": schema, **step}


@pytest.mark.parametrize("asked", list(_ASKS))
async def test_the_engine_s_ask_waits_for_the_person_and_their_answer_reaches_the_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], asked: str
) -> None:
    question, schema, answer = _ASKS[asked]
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, steps([_form_ask(question, schema)]))
    raised = await event(api, session_id, "ask")
    assert raised["turn"] == number
    assert (raised["data"]["question"], raised["data"]["answer_format"]) == (question, "form")
    assert raised["data"]["on_expiry"] == "resume"
    assert raised["frame_id"]
    await state(api, session_id, "waiting")
    ask_id = raised["data"]["ask_id"]
    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": answer})

    await turn_ended(api, session_id, number)
    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert ended["ask"]["ask_id"] == ask_id
    assert ended["end"] == {"id": ended["end"]["id"], "ask_id": ask_id, "outcome": "answered", "answer": answer}
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_question_the_person_cancels_reaches_the_engine_withdrawn_with_its_cause(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    question, schema, _ = _ASKS["question"]
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, steps([_form_ask(question, schema)]))
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    await api.post(f"/api/interactions/{ask_id}/cancel")

    await turn_ended(api, session_id, number)
    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "cancelled"}
    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert (ended["end"]["outcome"], ended["end"]["cause"]) == ("withdrawn", "cancelled")
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_question_nobody_answers_reaches_the_engine_expired_and_its_turn_goes_on(
    short_ask_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    question, schema, _ = _ASKS["question"]
    api, session_id = await playing(short_ask_stack, uniq)
    number = await sent_turn(api, session_id, steps([_form_ask(question, schema)]))
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]

    expired = await event(api, session_id, "ask.expired", deadline=SESSION_DEADLINE * 2)
    assert expired["data"] == {"ask_id": ask_id, "on_expiry": "resume"}
    ended = await turn_ended(api, session_id, number)
    assert ended["data"]["stopped"] is False
    (asked,) = await written_down(engine_home(short_ask_stack, session_id), "requests", 1)
    assert asked["end"]["outcome"] == "expired"
    await close(api, session_id)


async def test_a_background_agent_s_ask_is_raised_through_its_work_and_its_answer_reaches_the_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    question, schema, answer = _ASKS["permission prompt"]
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    work = "task-1"
    turn = [{"event": "background.started", "data": {"work_id": work, "label": "Review the change"}}]
    after = [
        _form_ask(question, schema, work_id=work),
        {"event": "background.finished", "data": {"work_id": work, "ok": True, "result": "reviewed"}, "work_id": work},
    ]
    number = await sent_turn(api, session_id, steps(turn, after))
    await turn_ended(api, session_id, number)
    raised = await event(api, session_id, "ask")
    assert raised["turn"] == number
    assert raised["work_id"] == work
    await api.post(f"/api/interactions/{raised['data']['ask_id']}/answer", json={"answer": answer})

    finished = await event(api, session_id, "background.finished")
    assert (finished["turn"], finished["work_id"], finished["data"]["result"]) == (number, work, "reviewed")
    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert (ended["end"]["outcome"], ended["end"]["answer"]) == ("answered", answer)
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_an_ask_raised_before_a_take_over_is_matched_by_its_frame_and_raised_once(
    takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    question, schema, answer = _ASKS["plan approval"]
    api, session_id = await playing(takeover_stack, uniq)
    number = await sent_turn(api, session_id, steps([_form_ask(question, schema)]))
    raised = await event(api, session_id, "ask")
    lose_the_holder(takeover_stack)
    await api.post(f"/api/interactions/{raised['data']['ask_id']}/answer", json={"answer": answer})

    ended = await turn_ended(api, session_id, number, deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is False
    assert len(await events_named(api, session_id, "ask")) == 1
    (asked,) = await written_down(engine_home(takeover_stack, session_id), "requests", 1)
    assert (asked["ask"]["ask_id"], asked["end"]["answer"]) == (raised["data"]["ask_id"], answer)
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
