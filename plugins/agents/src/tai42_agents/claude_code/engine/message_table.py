"""Claude Code's messages read into the session's events: the one table, and whose each message is.

=============================================  ==================================================  =================
message                                        events                                              whose
=============================================  ==================================================  =================
a stream event with a text delta               ``message.delta``                                   the turn in flight
a stream event with a thinking delta's text    ``reasoning.delta``                                 the turn in flight
any other stream event                         none                                                the turn in flight
an assistant message                           ``tool.call`` per tool use of the engine's own      the turn in flight
a user message with tool results               ``tool.result`` per result of such a call           the turn in flight
any other user message, an echo                none                                                the turn in flight
a result                                       ``message.final``, or ``error`` where it failed     the turn in flight
any of those with a ``parent_tool_use_id``     the same                                            its agent's
a task's start, update or notification         the background work's                               its task's
every other message                            none                                                the engine's
=============================================  ==================================================  =================

The bridge server's tools write their own events, so a use of one makes none here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from enum import Enum, auto
from typing import Any, Final, TypeIs

from claude_agent_sdk import (
    AssistantMessage,
    ContentBlock,
    Message,
    ResultMessage,
    StreamEvent,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from .bridge_names import BRIDGE_TOOL_PREFIX
from .error_codes import ErrorCode
from .protocol import EngineEvent

TurnMessage = StreamEvent | AssistantMessage | UserMessage
TaskMessage = TaskStartedMessage | TaskUpdatedMessage | TaskNotificationMessage

#: The result of a turn that ended at the cost limit.
COST_LIMIT_SUBTYPE: Final = "error_max_budget_usd"
_BOUND_SUBTYPES: Final = frozenset({"error_max_turns", COST_LIMIT_SUBTYPE})
_ABORTED_REASONS: Final = frozenset({"aborted_streaming", "aborted_tools"})


class Owner(Enum):
    """Whose a message is."""

    #: The turn in flight's, which it begins where none is.
    TURN = auto()
    #: A subagent's: the open work's it runs in, else the turn in flight's.
    AGENT = auto()
    #: A task's: the open work's it runs in, else the turn in flight's.
    TASK = auto()
    #: No turn's: it says something of the engine.
    ENGINE = auto()


def owner_of(message: Message) -> Owner:
    """Whose ``message`` is."""
    if isinstance(message, TaskMessage):
        return Owner.TASK
    if isinstance(message, ResultMessage):
        return Owner.TURN
    if isinstance(message, TurnMessage):
        return Owner.TURN if message.parent_tool_use_id is None else Owner.AGENT
    return Owner.ENGINE


def is_echo(message: Message) -> bool:
    """Whether ``message`` is a user row shown again, and no tool's result."""
    return isinstance(message, UserMessage) and message.parent_tool_use_id is None and not any(_tool_results(message))


def error_event(code: ErrorCode, message: str) -> EngineEvent:
    """The ``error`` event of ``code``."""
    return EngineEvent(name="error", data={"code": code.value, "message": message})


def error_failing_its_turn(error: EngineEvent) -> EngineEvent:
    """The ``error`` event marked as the one its turn ends by; unmarked, the turn goes on after it."""
    return EngineEvent(name=error.name, data={**error.data, "fails_turn": True})


class MessageTable:
    """The table over the messages of one engine: a tool's result is named by the call it answers."""

    def __init__(self) -> None:
        """Know no call yet."""
        self._tool_names: dict[str, str] = {}

    def events(self, message: TurnMessage) -> list[EngineEvent]:
        """The events of a message of a turn's or a subagent's."""
        if isinstance(message, StreamEvent):
            return _delta_events(message.event)
        if isinstance(message, AssistantMessage):
            return [self._call(block) for block in message.content if _is_own_tool_use(block)]
        return [self._result(block) for block in _tool_results(message) if block.tool_use_id in self._tool_names]

    def _call(self, block: ToolUseBlock) -> EngineEvent:
        self._tool_names[block.id] = block.name
        return EngineEvent(name="tool.call", data={"call_id": block.id, "name": block.name, "arguments": block.input})

    def _result(self, block: ToolResultBlock) -> EngineEvent:
        name = self._tool_names.pop(block.tool_use_id)
        data: dict[str, Any] = {"call_id": block.tool_use_id, "name": name, "ok": not block.is_error}
        if block.is_error:
            data["error"] = _text_of(block.content) or f"the tool {name} failed and said nothing"
        else:
            data["result"] = block.content
        return EngineEvent(name="tool.result", data=data)


def _delta_events(event: Mapping[str, Any]) -> list[EngineEvent]:
    """The event of a raw stream event that carries a piece of the answer's or the thinking's text."""
    if event.get("type") != "content_block_delta":
        return []
    delta = event["delta"]
    if delta["type"] == "text_delta":
        return [EngineEvent(name="message.delta", data={"text": delta["text"]})]
    # Thinking whose text is not returned streams deltas that carry an estimate of its tokens alone.
    if delta["type"] == "thinking_delta" and delta.get("thinking"):
        return [EngineEvent(name="reasoning.delta", data={"text": delta["thinking"]})]
    return []


def result_events(
    result: ResultMessage, *, is_interrupted: bool, ends_turn: bool, with_log_tail: Callable[[str], str]
) -> list[EngineEvent]:
    """The event of a result: its error where it failed, else its answer; none where it holds neither.

    ``is_interrupted`` says the daemon sent the interrupt for the result's turn: its abort is then no error, the stop or
    the timeout naming that end. ``ends_turn`` says the turn ends at the result, so an error of it fails the turn. An
    error that is no bound the template set has the engine's log behind its text, by ``with_log_tail``.
    """
    if result.is_error and not (is_interrupted and _is_aborted(result)):
        error = _result_error(result, with_log_tail)
        return [error_failing_its_turn(error) if ends_turn else error]
    if result.result or result.structured_output is not None:
        data = {"text": result.result or "", "structured": result.structured_output}
        return [EngineEvent(name="message.final", data=data)]
    return []


def _is_aborted(result: ResultMessage) -> bool:
    return result.terminal_reason in _ABORTED_REASONS and result.subtype not in _BOUND_SUBTYPES


def _result_error(result: ResultMessage, with_log_tail: Callable[[str], str]) -> EngineEvent:
    if result.subtype in _BOUND_SUBTYPES:
        return error_event(ErrorCode.TURN_BOUND, f"the turn ended at its bound: {result.subtype}")
    said = "; ".join(result.errors or []).strip() or (result.result or "").strip()
    text = said or f"the engine ended the turn with {result.subtype}"
    return error_event(ErrorCode.ENGINE_RESULT_ERROR, with_log_tail(text))


def _is_own_tool_use(block: ContentBlock) -> TypeIs[ToolUseBlock]:
    return isinstance(block, ToolUseBlock) and not block.name.startswith(BRIDGE_TOOL_PREFIX)


def _tool_results(message: UserMessage) -> Iterator[ToolResultBlock]:
    if not isinstance(message.content, str):
        yield from (block for block in message.content if isinstance(block, ToolResultBlock))


def _text_of(content: str | list[dict[str, Any]] | None) -> str:
    if isinstance(content, list):
        content = "\n".join(block["text"] for block in content if block.get("type") == "text")
    return (content or "").strip()
