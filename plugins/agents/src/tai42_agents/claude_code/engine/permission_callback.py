"""The engine's one permission callback: what it asks a person, and what it reads back.

Each decision is one ``form`` ask of the session's: the engine's questions, the approval of its plan, and
every other tool call its rules ask about.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Final

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from .asks import QUESTION_EXPIRED
from .background_work import Binding
from .protocol import AnswerFrame, AskFrame, AskRaisedFrame

#: Sends the ``ask`` frame built for the ``seq`` it is given, and returns the frame that ends the ask: the
#: platform's refusal to raise it, or its ``answer``.
type SendAsk = Callable[[Callable[[int], AskFrame]], Awaitable[AskRaisedFrame | AnswerFrame]]

_NO_PLAN_QUESTION: Final = "The agent asks to leave plan mode and start the work, but has written no plan."
_DEFAULT_FEEDBACK: Final = "revise the plan"


class PermissionCallback:
    """Carries each decision the engine asks for to the session's person."""

    def __init__(
        self,
        *,
        work_of: Callable[[str], Awaitable[Binding | None]],
        turn_in_flight: Callable[[], Awaitable[int]],
        send_ask: SendAsk,
    ) -> None:
        """Ask through ``send_ask``, for the agent ``work_of`` answers for, or for the turn in flight.

        ``work_of`` answers ``None`` for an agent whose newest run a refused turn started, whose ask is denied.
        """
        self._work_of = work_of
        self._turn_in_flight = turn_in_flight
        self._send_ask = send_ask

    async def decide_tool_call(
        self, tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        """The SDK's ``can_use_tool``."""
        match tool_name:
            case "EnterPlanMode":
                return PermissionResultAllow()
            case "AskUserQuestion":
                return await self._ask_questions(tool_input, context)
            case "ExitPlanMode":
                return await self._ask_plan_approval(tool_input, context)
            case _:
                return await self._ask_permission(tool_name, tool_input, context)

    async def _ask_questions(
        self, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        questions = tool_input["questions"]
        schema = question_form_schema(questions)
        answer = await self._ask("\n".join(question["question"] for question in questions), schema, context)
        if isinstance(answer, PermissionResultDeny):
            return answer
        return PermissionResultAllow(updated_input={**tool_input, "answers": question_answers(questions, answer)})

    async def _ask_plan_approval(
        self, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        question = await asyncio.to_thread(plan_approval_question, tool_input)
        schema = _form({"decision": _choice(["approve", "revise"]), "feedback": {"type": "string"}}, ["decision"])
        answer = await self._ask(question, schema, context)
        if isinstance(answer, PermissionResultDeny):
            return answer
        match answer["decision"]:
            case "approve":
                return PermissionResultAllow()
            case "revise":
                return PermissionResultDeny(message=answer.get("feedback") or _DEFAULT_FEEDBACK)
            case decision:
                raise ValueError(f"not a decision on a plan: {decision!r}")

    async def _ask_permission(
        self, tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        schema = _form({"decision": _choice(["allow", "deny"])}, ["decision"])
        answer = await self._ask(prompt_question(tool_name, tool_input, context), schema, context)
        if isinstance(answer, PermissionResultDeny):
            return answer
        match answer["decision"]:
            case "allow":
                return PermissionResultAllow()
            case "deny":
                return PermissionResultDeny(message=f"the person denied {tool_name}")
            case decision:
                raise ValueError(f"not a decision on a tool call: {decision!r}")

    async def _ask(
        self, question: str, schema: dict[str, Any], context: ToolPermissionContext
    ) -> dict[str, Any] | PermissionResultDeny:
        """The person's answer to the form, or the denial of an ask that ended with none."""
        if context.agent_id is None:
            binding = Binding(turn=await self._turn_in_flight())
        else:
            binding = await self._work_of(context.agent_id)
            if binding is None:
                return PermissionResultDeny(message="ask outside a turn names no open work")

        def ask_frame(seq: int) -> AskFrame:
            return AskFrame(
                seq=seq,
                turn=binding.turn,
                work_id=binding.work_id,
                question=question,
                answer_format="form",
                schema=schema,
            )

        match await self._send_ask(ask_frame):
            case AnswerFrame(outcome="answered", answer=dict(answer)):
                return answer
            case AnswerFrame(outcome="expired"):
                return PermissionResultDeny(message=QUESTION_EXPIRED)
            case AnswerFrame(outcome="withdrawn", cause=cause):
                return PermissionResultDeny(message=f"the question was withdrawn ({cause})")
            case AskRaisedFrame(error=str(refusal)):
                return PermissionResultDeny(message=refusal)
            case end:
                raise ValueError(f"not the end of a form ask: {end!r}")


def question_form_schema(questions: list[dict[str, Any]]) -> dict[str, Any]:
    """The form of the engine's questions: ``q1`` to ``qn`` in their order, each a required choice."""
    properties = {f"q{number}": _question_property(question) for number, question in enumerate(questions, start=1)}
    return _form(properties, list(properties))


def question_answers(questions: list[dict[str, Any]], answer: dict[str, Any]) -> dict[str, str]:
    """The form's answer as the engine reads it: by each question's text, the labels picked joined by a comma."""
    answers: dict[str, str] = {}
    for number, question in enumerate(questions, start=1):
        picked = answer[f"q{number}"]
        answers[question["question"]] = ", ".join(picked) if isinstance(picked, list) else picked
    return answers


def plan_approval_question(tool_input: dict[str, Any]) -> str:
    """The text of the engine's plan, or that it has written none."""
    plan_file = tool_input.get("planFilePath")
    return _NO_PLAN_QUESTION if plan_file is None else Path(plan_file).read_text(encoding="utf-8")


def prompt_question(tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext) -> str:
    """The tool call, with why it is asked about and the path it was stopped at where the engine names them."""
    lines = [tool_name, json.dumps(tool_input, indent=2, ensure_ascii=False)]
    if context.decision_reason is not None:
        lines.append(f"Reason: {context.decision_reason}")
    if context.blocked_path is not None:
        lines.append(f"Blocked path: {context.blocked_path}")
    return "\n".join(lines)


def _question_property(question: dict[str, Any]) -> dict[str, Any]:
    options = question.get("options")
    if "kind" in question or not options:
        raise ValueError(f"the question has no form, it is no choice among options: {question['question']!r}")
    choice = _choice([option["label"] for option in options])
    described = {
        "title": question["question"],
        "description": "\n".join(f"{option['label']}: {option['description']}" for option in options),
    }
    if question.get("multiSelect"):
        return {"type": "array", "items": choice, **described}
    return {**choice, **described}


def _choice(labels: list[str]) -> dict[str, Any]:
    return {"type": "string", "enum": labels}


def _form(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}
