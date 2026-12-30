"""The permission callback: each ask it raises, whose it is, and what the engine reads for each end of it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from claude_agent_sdk import Message, PermissionResultAllow, PermissionResultDeny, ToolPermissionContext
from claude_agent_sdk._internal.message_parser import parse_message

from tai42_agents.claude_code.engine.background_work import Binding, EngineTasks
from tai42_agents.claude_code.engine.permission_callback import (
    PermissionCallback,
    plan_approval_question,
    question_answers,
    question_form_schema,
)
from tai42_agents.claude_code.engine.protocol import AnswerFrame, AskFrame, AskRaisedFrame, ToolPermission
from tai42_agents.claude_code.engine.task_lineage import TaskLineage

SEQ = 12
TURN = 3
NO_PLAN = "The agent asks to leave plan mode and start the work, but has written no plan."
DECISION_FORM = {
    "type": "object",
    "properties": {"decision": {"type": "string", "enum": ["allow", "deny"]}},
    "required": ["decision"],
}
PLAN_FORM = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["approve", "revise"]},
        "feedback": {"type": "string"},
    },
    "required": ["decision"],
}
COLOR = {
    "question": "Which color?",
    "header": "Color",
    "options": [{"label": "Red", "description": "warm"}, {"label": "Blue", "description": "cold"}],
    "multiSelect": False,
}
SIZES = {
    "question": "Which sizes?",
    "header": "Size",
    "options": [{"label": "S", "description": "small"}, {"label": "L", "description": "large"}],
    "multiSelect": True,
}
COLOR_PROPERTY = {
    "type": "string",
    "enum": ["Red", "Blue"],
    "title": "Which color?",
    "description": "Red: warm\nBlue: cold",
}
SIZES_PROPERTY = {
    "type": "array",
    "items": {"type": "string", "enum": ["S", "L"]},
    "title": "Which sizes?",
    "description": "S: small\nL: large",
}


def answered(answer: Any) -> AnswerFrame:
    return AnswerFrame(id="d1", ask_id="a1", outcome="answered", answer=answer)


EXPIRED = AnswerFrame(id="d1", ask_id="a1", outcome="expired")
WITHDRAWN = AnswerFrame(id="d1", ask_id="a1", outcome="withdrawn", cause="stopped")
REFUSED = AskRaisedFrame(seq=SEQ, error="work w is not open")


@dataclass
class Person:
    """Ends every ask with ``end``, and keeps the frames that asked."""

    end: AskRaisedFrame | AnswerFrame
    asked: list[AskFrame] = field(default_factory=list)

    async def send_ask(self, ask_frame: Callable[[int], AskFrame]) -> AskRaisedFrame | AnswerFrame:
        self.asked.append(ask_frame(SEQ))
        return self.end


async def _read_received() -> None:
    """Nothing is unread."""


async def _turn_in_flight() -> int:
    return TURN


async def _no_agent(agent_id: str) -> Binding:
    raise AssertionError(f"asked whose work {agent_id} is")


def _platform_tool(engine_name: str) -> str | None:
    return "send.message" if engine_name == "mcp__tai42__send_message" else None


def callback(person: Person) -> PermissionCallback:
    return PermissionCallback(
        work_of=_no_agent, turn_in_flight=_turn_in_flight, send_ask=person.send_ask, platform_tool_of=_platform_tool
    )


def form_ask(question: str | ToolPermission, schema: dict[str, Any]) -> AskFrame:
    return AskFrame(seq=SEQ, turn=TURN, question=question, answer_format="form", schema=schema)


# --- The question ---------------------------------------------------------------------------


def test_a_question_is_one_form_ask_answered_by_its_text() -> None:
    async def go() -> None:
        person = Person(answered({"q1": "Red"}))
        tool_input = {"questions": [COLOR], "metadata": {"source": "x"}}
        result = await callback(person).decide_tool_call("AskUserQuestion", tool_input, ToolPermissionContext())
        assert result == PermissionResultAllow(updated_input={**tool_input, "answers": {"Which color?": "Red"}})
        schema = {"type": "object", "properties": {"q1": COLOR_PROPERTY}, "required": ["q1"]}
        assert person.asked == [form_ask("Which color?", schema)]

    asyncio.run(go())


def test_two_questions_are_one_ask() -> None:
    async def go() -> None:
        person = Person(answered({"q1": "Blue", "q2": ["S", "L"]}))
        tool_input = {"questions": [COLOR, SIZES]}
        result = await callback(person).decide_tool_call("AskUserQuestion", tool_input, ToolPermissionContext())
        answers = {"Which color?": "Blue", "Which sizes?": "S, L"}
        assert result == PermissionResultAllow(updated_input={**tool_input, "answers": answers})
        schema = {
            "type": "object",
            "properties": {"q1": COLOR_PROPERTY, "q2": SIZES_PROPERTY},
            "required": ["q1", "q2"],
        }
        assert person.asked == [form_ask("Which color?\nWhich sizes?", schema)]

    asyncio.run(go())


def test_the_answers_follow_the_questions_order() -> None:
    assert question_answers([SIZES, COLOR], {"q2": "Red", "q1": ["L"]}) == {"Which sizes?": "L", "Which color?": "Red"}


@pytest.mark.parametrize(
    "question",
    [
        {"question": "How many?", "header": "N"},
        {"question": "How many?", "header": "N", "options": []},
        {**COLOR, "question": "How many?", "kind": "choice"},
    ],
)
def test_a_question_that_is_no_choice_raises_and_asks_nobody(question: dict[str, Any]) -> None:
    async def go() -> None:
        person = Person(answered({}))
        with pytest.raises(
            ValueError, match=r"^the question has no form, it is no choice among options: 'How many\?'$"
        ):
            await callback(person).decide_tool_call(
                "AskUserQuestion", {"questions": [question]}, ToolPermissionContext()
            )
        assert person.asked == []

    asyncio.run(go())


def test_a_question_with_no_multi_select_is_one_choice() -> None:
    question = {name: value for name, value in COLOR.items() if name != "multiSelect"}
    assert question_form_schema([question])["properties"] == {"q1": COLOR_PROPERTY}


# --- Plan approval --------------------------------------------------------------------------


def test_entering_plan_mode_is_allowed_and_asks_nobody() -> None:
    async def go() -> None:
        person = Person(answered({}))
        result = await callback(person).decide_tool_call("EnterPlanMode", {}, ToolPermissionContext())
        assert result == PermissionResultAllow()
        assert person.asked == []

    asyncio.run(go())


def test_a_plan_is_asked_about_by_its_files_text(tmp_path: Path) -> None:
    async def go() -> None:
        plan = tmp_path / "plan.md"
        plan.write_text("# The plan\nstep \u00e9", encoding="utf-8")
        person = Person(answered({"decision": "approve"}))
        tool_input = {"plan": "another text", "planFilePath": str(plan)}
        result = await callback(person).decide_tool_call("ExitPlanMode", tool_input, ToolPermissionContext())
        assert result == PermissionResultAllow()
        assert person.asked == [form_ask("# The plan\nstep \u00e9", PLAN_FORM)]

    asyncio.run(go())


def test_an_exit_with_no_plan_is_asked_about_all_the_same() -> None:
    async def go() -> None:
        person = Person(answered({"decision": "approve"}))
        result = await callback(person).decide_tool_call("ExitPlanMode", {}, ToolPermissionContext())
        assert result == PermissionResultAllow()
        assert person.asked == [form_ask(NO_PLAN, PLAN_FORM)]

    asyncio.run(go())


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"decision": "revise", "feedback": "add a test"}, "add a test"),
        ({"decision": "revise", "feedback": ""}, "revise the plan"),
        ({"decision": "revise"}, "revise the plan"),
    ],
)
def test_a_plan_to_revise_is_denied_with_the_feedback(answer: dict[str, str], message: str) -> None:
    async def go() -> None:
        result = await callback(Person(answered(answer))).decide_tool_call("ExitPlanMode", {}, ToolPermissionContext())
        assert result == PermissionResultDeny(message=message)

    asyncio.run(go())


def test_a_plan_file_that_cannot_be_read_raises_and_asks_nobody(tmp_path: Path) -> None:
    async def go() -> None:
        person = Person(answered({"decision": "approve"}))
        tool_input = {"planFilePath": str(tmp_path / "gone.md")}
        with pytest.raises(FileNotFoundError):
            await callback(person).decide_tool_call("ExitPlanMode", tool_input, ToolPermissionContext())
        assert person.asked == []

    asyncio.run(go())


def test_the_plan_approval_question_of_no_plan() -> None:
    assert plan_approval_question({}) == NO_PLAN


# --- Every other call -----------------------------------------------------------------------


@pytest.mark.parametrize(("tool_name", "platform_tool"), [("Bash", None), ("mcp__tai42__send_message", "send.message")])
def test_another_call_is_asked_about_by_its_names_and_its_input_as_given(
    tool_name: str, platform_tool: str | None
) -> None:
    async def go() -> None:
        question = ToolPermission(
            tool_name=tool_name,
            platform_tool=platform_tool,
            tool_input={"text": "h\u00e9"},
            reason=None,
            blocked_path=None,
        )
        allowing = Person(answered({"decision": "allow"}))
        denying = Person(answered({"decision": "deny"}))
        call = (tool_name, {"text": "h\u00e9"}, ToolPermissionContext())
        assert await callback(allowing).decide_tool_call(*call) == PermissionResultAllow()
        assert await callback(denying).decide_tool_call(*call) == PermissionResultDeny(
            message=f"the person denied {tool_name}"
        )
        assert allowing.asked == denying.asked == [form_ask(question, DECISION_FORM)]

    asyncio.run(go())


def test_another_calls_ask_carries_the_reason_and_the_blocked_path() -> None:
    async def go() -> None:
        person = Person(answered({"decision": "allow"}))
        context = ToolPermissionContext(decision_reason="a hook asked", blocked_path="/etc/x")
        await callback(person).decide_tool_call("Read", {}, context)
        question = ToolPermission(
            tool_name="Read", platform_tool=None, tool_input={}, reason="a hook asked", blocked_path="/etc/x"
        )
        assert person.asked == [form_ask(question, DECISION_FORM)]

    asyncio.run(go())


# --- The ends of an ask ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("end", "message"),
    [
        (EXPIRED, "nobody answered before the question expired"),
        (WITHDRAWN, "the question was withdrawn (stopped)"),
        (REFUSED, "work w is not open"),
    ],
)
@pytest.mark.parametrize(
    ("tool_name", "tool_input"), [("AskUserQuestion", {"questions": [COLOR]}), ("ExitPlanMode", {}), ("Bash", {})]
)
def test_an_ask_with_no_answer_is_denied_with_its_text(
    tool_name: str, tool_input: dict[str, Any], end: AskRaisedFrame | AnswerFrame, message: str
) -> None:
    async def go() -> None:
        result = await callback(Person(end)).decide_tool_call(tool_name, tool_input, ToolPermissionContext())
        assert result == PermissionResultDeny(message=message)

    asyncio.run(go())


@pytest.mark.parametrize(
    ("tool_name", "text"),
    [("ExitPlanMode", "not a decision on a plan: 'maybe'"), ("Bash", "not a decision on a tool call: 'maybe'")],
)
def test_a_decision_of_no_choice_raises(tool_name: str, text: str) -> None:
    async def go() -> None:
        person = Person(answered({"decision": "maybe"}))
        with pytest.raises(ValueError, match=f"^{text}$"):
            await callback(person).decide_tool_call(tool_name, {}, ToolPermissionContext())

    asyncio.run(go())


@pytest.mark.parametrize("end", [answered("yes"), AskRaisedFrame(seq=SEQ, ask_id="a1")])
def test_a_frame_that_ends_no_form_ask_raises(end: AskRaisedFrame | AnswerFrame) -> None:
    async def go() -> None:
        with pytest.raises(ValueError, match=r"^not the end of a form ask: "):
            await callback(Person(end)).decide_tool_call("Bash", {}, ToolPermissionContext())

    asyncio.run(go())


def test_a_send_that_raises_is_not_caught() -> None:
    async def go() -> None:
        async def send_ask(ask_frame: Callable[[int], AskFrame]) -> AnswerFrame:
            raise ConnectionError("no relay")

        asking = PermissionCallback(
            work_of=_no_agent, turn_in_flight=_turn_in_flight, send_ask=send_ask, platform_tool_of=_platform_tool
        )
        with pytest.raises(ConnectionError, match=r"^no relay$"):
            await asking.decide_tool_call("Bash", {}, ToolPermissionContext())

    asyncio.run(go())


def test_a_turn_that_cannot_be_told_raises_and_asks_nobody() -> None:
    async def go() -> None:
        async def turn_in_flight() -> int:
            raise LookupError("no turn")

        person = Person(answered({"decision": "allow"}))
        asking = PermissionCallback(
            work_of=_no_agent, turn_in_flight=turn_in_flight, send_ask=person.send_ask, platform_tool_of=_platform_tool
        )
        with pytest.raises(LookupError, match=r"^no turn$"):
            await asking.decide_tool_call("Bash", {}, ToolPermissionContext())
        assert person.asked == []

    asyncio.run(go())


def test_an_agent_whose_work_cannot_be_told_raises_and_asks_nobody() -> None:
    async def work_of(agent_id: str) -> None:
        raise LookupError(f"no task {agent_id}")

    async def go() -> None:
        person = Person(answered({"decision": "allow"}))
        asking = PermissionCallback(
            work_of=work_of, turn_in_flight=_turn_in_flight, send_ask=person.send_ask, platform_tool_of=_platform_tool
        )
        with pytest.raises(LookupError, match=r"^no task agent$"):
            await asking.decide_tool_call("Bash", {}, ToolPermissionContext(agent_id="agent"))
        assert person.asked == []

    asyncio.run(go())


@pytest.mark.parametrize(
    ("tool_name", "tool_input"), [("AskUserQuestion", {"questions": [COLOR]}), ("ExitPlanMode", {}), ("Bash", {})]
)
def test_the_ask_of_an_agent_of_a_refused_turn_is_denied_and_not_sent(
    tool_name: str, tool_input: dict[str, Any]
) -> None:
    async def work_of(agent_id: str) -> None:
        assert agent_id == "agent"

    async def go() -> None:
        person = Person(answered({}))
        asking = PermissionCallback(
            work_of=work_of, turn_in_flight=_turn_in_flight, send_ask=person.send_ask, platform_tool_of=_platform_tool
        )
        result = await asking.decide_tool_call(tool_name, tool_input, ToolPermissionContext(agent_id="agent"))
        assert result == PermissionResultDeny(message="ask outside a turn names no open work")
        assert person.asked == []

    asyncio.run(go())


# --- Whose the ask is -----------------------------------------------------------------------


async def _tasks(*starts: dict[str, Any]) -> EngineTasks:
    """The tasks of agents started in turn 1."""
    lineage = TaskLineage()
    tasks = EngineTasks(
        lineage=lineage,
        turn_in_flight=_turn_in_flight,
        read_received=_read_received,
        event_result_max_bytes=64,
        outbox_dir=Path(".outbox"),
    )
    for start in starts:
        by = start.pop("by", None)
        call = {"role": "assistant", "model": "m", "stop_reason": None}
        call["content"] = [{"type": "tool_use", "id": f"{start['task_id']}-call", "name": "Agent", "input": {}}]
        by_call = None if by is None else f"{by}-call"
        lineage.read_calls(
            cast("Message", parse_message({"type": "assistant", "message": call, "parent_tool_use_id": by_call}))
        )
        raw = {"type": "system", "subtype": "task_started", "description": "d", "uuid": "u", "session_id": "s"}
        raw |= {"tool_use_id": f"{start['task_id']}-call", "run_id": f"{start['task_id']}-run"}
        message: Any = parse_message(raw | start)
        lineage.read_start(message)
        await tasks.read(message, 1)
    return tasks


@pytest.mark.parametrize(
    ("starts", "turn", "work_id"),
    [
        ([{"task_id": "agent", "is_backgrounded": True}], 1, "agent-run"),
        ([{"task_id": "agent", "is_backgrounded": False}], TURN, None),
        (
            [
                {"task_id": "outer", "is_backgrounded": True},
                {"task_id": "agent", "is_backgrounded": False, "by": "outer"},
            ],
            1,
            "outer-run",
        ),
    ],
)
def test_an_agents_ask_is_its_nearest_open_works_else_the_turn_in_flights(
    starts: list[dict[str, Any]], turn: int, work_id: str | None
) -> None:
    async def go() -> None:
        async def no_turn() -> int:
            raise AssertionError("asked for the turn in flight")

        person = Person(answered({"decision": "allow"}))
        tasks = await _tasks(*starts)
        asking = PermissionCallback(
            work_of=tasks.work_of, turn_in_flight=no_turn, send_ask=person.send_ask, platform_tool_of=_platform_tool
        )
        await asking.decide_tool_call("Bash", {}, ToolPermissionContext(agent_id="agent"))
        stamp: dict[str, Any] = {} if work_id is None else {"work_id": work_id}
        question = ToolPermission(tool_name="Bash", platform_tool=None, tool_input={}, reason=None, blocked_path=None)
        assert person.asked == [
            AskFrame(seq=SEQ, turn=turn, question=question, answer_format="form", schema=DECISION_FORM, **stamp)
        ]

    asyncio.run(go())
