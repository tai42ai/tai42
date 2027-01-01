"""The pause's hook: the first ``before_model`` hook of a model call's loop where the run can pause.

It reads the step's tool messages that came back as a pause (the tool handle's own mark on the message, beside its text)
and stops the graph once for all of them, the step's other results standing; on resume it puts each answer in its tool
call's place (:func:`answered_message`, the one function a takedown writes a member's place with too). The scan is pure
and the replace is by message id, so the hook is safe to run twice, as ``interrupt`` does.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple, cast, override

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AnyMessage, BaseMessage, ToolMessage
from langgraph.prebuilt.tool_node import msg_content_output
from langgraph.types import interrupt
from tai42_kit.llm.platform_tools import message_pause, plain_result_content

from tai42_skeleton.operations.model_call.pause.errors import PauseMarkerError

# The key a pause interrupt's value carries, by which the drive tells it by its shape.
PAUSE_PAYLOAD_KEY: Final[str] = "tai42:model_call_pause"

# The key an answer carries in place of a value to say the awaited call failed: the tool's error the model reads.
PARK_ANSWER_ERROR_KEY: Final[str] = "tai42:model_call_pause_error"

# What stands in the place of a pause a later call on the thread found.
LEFT_PAUSE_END: Final[str] = "withdrawn: no answer had reached this point of the conversation when a later call went on"


def park_error_answer(detail: str) -> dict[str, str]:
    """The answer value that resumes a park with a FAILURE.

    ``detail`` is what the model reads as the tool's error.
    """
    return {PARK_ANSWER_ERROR_KEY: detail}


def read_park_error_answer(answer: Any) -> str | None:
    """The failure detail an answer carries, or ``None`` for an ordinary answer.

    An ordinary answer is every value a human or an expiry marker delivers.
    """
    if isinstance(answer, dict) and PARK_ANSWER_ERROR_KEY in answer:
        detail = answer[PARK_ANSWER_ERROR_KEY]
        return detail if isinstance(detail, str) else str(detail)
    return None


def _trailing_tool_messages(messages: Sequence[BaseMessage]) -> list[ToolMessage]:
    """The ToolMessages produced since the last AIMessage — the current super-step's tool results.

    An empty list when the last message is not a tool result batch.
    """
    trailing: list[ToolMessage] = []
    for message in reversed(messages):
        if not isinstance(message, ToolMessage):
            break
        trailing.append(message)
    trailing.reverse()
    return trailing


def _scan_parks(messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    """Every paused ToolMessage of the current super-step as its slot and what its pause's marker holds.

    Each entry is ``{message_id, tool_call_id, name, interaction_id, expiry_at, caller_interaction_ids}``. A tool's
    text or data is never read for a pause, whatever its shape.
    """
    return [
        {
            **_message_slot(message),
            "interaction_id": marker["interaction_id"],
            "expiry_at": marker["expiry_at"],
            # The questions to the caller the marker carries: ``[id]`` for a ``to="caller"`` ask, those
            # of the nested run for its pause, none for a user ask.
            "caller_interaction_ids": marker["caller_interaction_ids"],
        }
        for message in _trailing_tool_messages(messages)
        if (marker := message_pause(message)) is not None
    ]


def _message_slot(message: ToolMessage) -> dict[str, Any]:
    """The identity of a marked ToolMessage a replacement message is written against."""
    if message.id is None:
        # Every checkpointed message has a stable id (LangGraph stamps it before persistence); a
        # marked message with none could not be replaced in place, so refuse loudly rather than
        # substitute the wrong message.
        raise PauseMarkerError("a parked ToolMessage has no id to resume against")
    return {"message_id": message.id, "tool_call_id": message.tool_call_id, "name": message.name}


def _error_message(park: dict[str, Any], reason: str) -> ToolMessage:
    """The model-visible error ToolMessage a parked tool result is replaced by where its awaited outcome is a failure.

    An error RESULT, never a dropped marker: leaving the marker in place would hand the model
    the raw park JSON as if it were the tool's answer, and dropping the message would strand
    the tool_call unanswered. The id is the marked message's, so the reducer replaces it.
    """
    return ToolMessage(
        id=park["message_id"],
        content=reason,
        tool_call_id=park["tool_call_id"],
        name=park["name"],
        status="error",
    )


def answered_message(slot: dict[str, Any], answer: Any) -> ToolMessage:
    """The tool message put in a paused call's place: its answer as the tool's value, or its error.

    ``slot`` names the paused message (``message_id``, ``tool_call_id``, ``name``); the answer is written as a
    tool's value is while the loop runs. An answer that says the call failed (:func:`park_error_answer`) is the tool's
    error. The resume and a takedown write a member's place with this one function.
    """
    failure = read_park_error_answer(answer)
    if failure is not None:
        return _error_message(slot, failure)
    return ToolMessage(
        id=slot["message_id"],
        content=cast("str | list[str | dict[Any, Any]]", msg_content_output(plain_result_content(answer))),
        tool_call_id=slot["tool_call_id"],
        name=slot["name"],
    )


def paused_slots(messages: list[AnyMessage]) -> dict[str, dict[str, Any]]:
    """The step's paused tool messages by the interaction id their marker names, each as its slot."""
    return {park["interaction_id"]: park for park in _scan_parks(messages)}


class RunMarker(NamedTuple):
    """A pause a model call's run took, as its marker names it: its key, the questions it stands for, its deadline."""

    key: str
    questions: list[str]
    deadline: datetime | None


def run_markers(messages: Sequence[BaseMessage]) -> list[RunMarker]:
    """The pauses a model call's run took in the current super-step."""
    return [
        RunMarker(
            marker["interaction_id"],
            marker["interaction_ids"],
            datetime.fromisoformat(marker["expiry_at"]) if marker["expiry_at"] is not None else None,
        )
        for message in _trailing_tool_messages(messages)
        if (marker := message_pause(message)) is not None
    ]


def left_pause_ends(messages: Sequence[BaseMessage]) -> list[ToolMessage]:
    """The end of each pause the thread's last step holds, for a later call to write before its own messages."""
    return [answered_message(park, LEFT_PAUSE_END) for park in _scan_parks(messages)]


class PauseMiddleware(AgentMiddleware):
    """Stop the loop once for a step's pauses, and put their answers in their tool calls' places on resume."""

    @property
    @override
    def name(self) -> str:
        return "ModelCallPauseMiddleware"

    @override
    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Stop for the step's pauses, or put their answers in place on resume."""
        return _park_or_resume(state["messages"])

    @override
    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Stop for the step's pauses, or put their answers in place on resume."""
        return _park_or_resume(state["messages"])


def _park_or_resume(messages: list[AnyMessage]) -> dict[str, Any] | None:
    """The pure core both hook faces share.

    Park pass: ``interrupt`` ONCE with the ``{interaction_id: expiry}`` map for the paused siblings, and never returns.

    Resume pass: ``interrupt`` returns the ``{interaction_id: answer}`` map; rewrite each paused ToolMessage to its
    answer (same message id → the messages reducer replaces it in place). A marker whose interaction id is absent from
    the answers map is a partial resume and raises loudly — never a silent substitution.
    """
    parks = _scan_parks(messages)
    if not parks:
        return None

    # The step's questions to the caller, a nested run's handed on among them, so the pause's sentinel can tell
    # them from a person's.
    caller_ids = [question for park in parks for question in park["caller_interaction_ids"]]
    payload = {
        PAUSE_PAYLOAD_KEY: {
            "interactions": {park["interaction_id"]: park["expiry_at"] for park in parks},
            "caller_interaction_ids": caller_ids,
        }
    }
    answers = interrupt(payload)

    if not isinstance(answers, dict):
        raise PauseMarkerError(
            f"model call resume expected an {{interaction_id: answer}} map, got {type(answers).__name__}"
        )
    rewritten: list[ToolMessage] = []
    for park in parks:
        interaction_id = park["interaction_id"]
        if interaction_id not in answers:
            raise PauseMarkerError(f"model call resume is missing the answer for interaction {interaction_id!r}")
        rewritten.append(answered_message(park, answers[interaction_id]))
    return {"messages": rewritten}
