"""The pause's hook: the first ``before_model`` hook of a model call's loop where the run can pause.

It reads the step's tool messages that came back as a pause (the park marker the tool handle writes for a returned
``SuspendedInteraction``) and stops the graph once for all of them, the step's other results standing; on resume it
puts each answer in its tool call's place (:func:`answered_message`, the one function a takedown writes a member's
place with too). A pause this run may not claim, and a marker that is malformed, become the tool's error the model
reads. The scan is pure and the replace is by message id, so the hook is safe to run twice, as ``interrupt`` does.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple, cast

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AnyMessage, BaseMessage, ToolMessage
from langgraph.prebuilt.tool_node import msg_content_output
from langgraph.types import interrupt
from tai42_contract.interactions import MalformedParkMarkerError, NestedParkOwnershipError
from tai42_kit.interactions.park_adoption import assert_park_adoptable
from tai42_kit.interactions.park_marker import read_suspended_interaction_marker
from tai42_kit.llm.platform_tools import plain_result_content

from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL
from tai42_skeleton.operations.model_call.pause.errors import PauseMarkerError
from tai42_skeleton.runs.recorded_values import error_text

logger = logging.getLogger(__name__)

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


def _scan_parks(messages: Sequence[BaseMessage]) -> tuple[list[dict[str, Any]], list[ToolMessage]]:
    """Every parked ToolMessage in the current super-step as a marker dict, and refusals of malformed ones.

    Each entry is ``{message_id, tool_call_id, name, interaction_id, expiry_at, resume_owner,
    caller_interaction_ids}``. Nothing here decides adoptability; it only surfaces what the claim
    check needs. A ToolMessage whose content names an interaction under the reserved key but lacks
    a valid id list (:class:`~tai42_contract.interactions.MalformedParkMarkerError`) is never a
    park: it is logged and answered with a model-visible error ToolMessage, the treatment a refused
    park takes — tool-result content a model can shape must not abort the run.
    """
    parks: list[dict[str, Any]] = []
    refusals: list[ToolMessage] = []
    for message in _trailing_tool_messages(messages):
        try:
            marker = read_suspended_interaction_marker(message.content)
        except MalformedParkMarkerError as exc:
            logger.exception("refusing a malformed park marker on tool call %s", message.tool_call_id)
            refusals.append(_error_message(_message_slot(message), error_text(exc)))
            continue
        if marker is None:
            continue
        parks.append(
            {
                **_message_slot(message),
                "interaction_id": marker["interaction_id"],
                "expiry_at": marker.get("expiry_at"),
                # A marker naming no owner (content a model shaped) yields ``None``, which the
                # claim check refuses as a nested/foreign park.
                "resume_owner": marker.get("resume_owner"),
                # The caller subset the ask's marker carries (``[id]`` for a ``to="caller"`` ask,
                # empty for a user ask) — surfaced so the super-step's park receipt partitions
                # caller from user asks for the platform's ``visit`` normalisation.
                "caller_interaction_ids": marker["caller_interaction_ids"],
            }
        )
    return parks, refusals


def _message_slot(message: ToolMessage) -> dict[str, Any]:
    """The identity of a marked ToolMessage a replacement message is written against."""
    if message.id is None:
        # Every checkpointed message has a stable id (LangGraph stamps it before persistence); a
        # marked message with none could not be replaced in place, so refuse loudly rather than
        # substitute the wrong message.
        raise PauseMarkerError("a parked ToolMessage has no id to resume against")
    return {"message_id": message.id, "tool_call_id": message.tool_call_id, "name": message.name}


def _error_message(park: dict[str, Any], reason: str) -> ToolMessage:
    """The model-visible error ToolMessage a parked tool result is replaced by.

    Replaces a park this run may not claim, or one whose awaited outcome came back a failure.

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


def _partition_claimable(parks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[ToolMessage]]:
    """Split the super-step's parks into the ones THIS run may claim and error messages for the rest.

    This is the CLAIM POINT: recording resume state against an interaction is what the
    interrupt below leads to, so ownership is checked here — not only where a sentinel object
    crossed a tool face. A park reaches this scan as wire content, so a run that never saw the
    sentinel (a run that could not pause handed its caller the raw marker) is still
    stopped from claiming a park it does not own.
    """
    claimable: list[dict[str, Any]] = []
    refusals: list[ToolMessage] = []
    for park in parks:
        try:
            assert_park_adoptable(
                park["resume_owner"], interaction_id=park["interaction_id"], tool_name=park["name"] or "<unnamed>"
            )
        except NestedParkOwnershipError as exc:
            refusals.append(_error_message(park, error_text(exc)))
        else:
            claimable.append(park)
    return claimable, refusals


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
    parks, _malformed = _scan_parks(messages)
    return {park["interaction_id"]: park for park in parks}


class RunMarker(NamedTuple):
    """A pause a model call's run took, as its marker names it: its key, the questions it stands for, its deadline."""

    key: str
    questions: list[str]
    deadline: datetime | None


def run_markers(messages: Sequence[BaseMessage]) -> list[RunMarker]:
    """The pauses a model call's run took in the current super-step.

    A malformed marker, and one that names another resume owner or none, is passed over.
    """
    markers: list[RunMarker] = []
    for message in _trailing_tool_messages(messages):
        try:
            marker = read_suspended_interaction_marker(message.content)
            if marker is None or marker.get("resume_owner") != MODEL_CALL_RESUME_TOOL:
                continue
            expiry_at = marker.get("expiry_at")
            deadline = datetime.fromisoformat(expiry_at) if expiry_at is not None else None
        except (MalformedParkMarkerError, TypeError, ValueError):
            logger.info("model call: the malformed marker on tool call %s names no pause", message.tool_call_id)
            continue
        markers.append(RunMarker(marker["interaction_id"], marker["interaction_ids"], deadline))
    return markers


def left_pause_ends(messages: Sequence[BaseMessage]) -> list[ToolMessage]:
    """The end of each pause the thread's last step holds, for a later call to write before its own messages.

    A malformed marker ends as the error the hook answers it with.
    """
    parks, malformed = _scan_parks(messages)
    return [*(answered_message(park, LEFT_PAUSE_END) for park in parks), *malformed]


class PauseMiddleware(AgentMiddleware):
    """Stop the loop once for a step's pauses, and put their answers in their tool calls' places on resume."""

    name: str = "ModelCallPauseMiddleware"

    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Stop for the step's pauses, or put their answers in place on resume."""
        return _park_or_resume(state["messages"])

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Stop for the step's pauses, or put their answers in place on resume."""
        return _park_or_resume(state["messages"])


def _park_or_resume(messages: list[AnyMessage]) -> dict[str, Any] | None:
    """The pure core both hook faces share.

    Claim check: every park marker in the super-step is checked against this run's bound
    resume continuation. One it may not claim never enters the interrupt — it is replaced by a
    model-visible error ToolMessage, so the model reads the refusal and the turn continues.
    With NO claimable park left the hook returns those refusals and does not interrupt at all.

    Park pass: ``interrupt`` ONCE with the ``{interaction_id: expiry}`` map for the claimable
    siblings, and never returns.

    Resume pass: ``interrupt`` returns the ``{interaction_id: answer}`` map; rewrite each
    claimed ToolMessage's content to its answer (same message id → the messages reducer
    replaces it in place), alongside any refusals of the same super-step. A marker whose
    interaction id is absent from the answers map is a partial resume and raises loudly —
    never a silent substitution.
    """
    parks, malformed = _scan_parks(messages)
    if not parks:
        return {"messages": malformed} if malformed else None

    claimable, refusals = _partition_claimable(parks)
    refusals = malformed + refusals
    if not claimable:
        # Nothing of this super-step is this run's to park on. Answer the tool_calls with the
        # refusals and let the loop run on — never interrupt on another run's park.
        return {"messages": refusals}

    # The caller subset of the claimable super-step: an ask whose own id is in its marker's
    # caller subset is a ``to="caller"`` ask. Carried on the interrupt payload so the pause's
    # sentinel can tell the caller's questions from a person's.
    caller_ids = [p["interaction_id"] for p in claimable if p["interaction_id"] in p["caller_interaction_ids"]]
    payload = {
        PAUSE_PAYLOAD_KEY: {
            "interactions": {p["interaction_id"]: p["expiry_at"] for p in claimable},
            "caller_interaction_ids": caller_ids,
        }
    }
    answers = interrupt(payload)

    if not isinstance(answers, dict):
        raise PauseMarkerError(
            f"model call resume expected an {{interaction_id: answer}} map, got {type(answers).__name__}"
        )
    rewritten: list[ToolMessage] = []
    for park in claimable:
        interaction_id = park["interaction_id"]
        if interaction_id not in answers:
            raise PauseMarkerError(f"model call resume is missing the answer for interaction {interaction_id!r}")
        rewritten.append(answered_message(park, answers[interaction_id]))
    # The refusals ride the SAME update as the answers: a super-step mixing a park this run
    # owns with one it does not resolves both in one step, so the model never meets a raw
    # marker as a tool result.
    return {"messages": rewritten + refusals}
