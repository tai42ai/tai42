"""``KindEvent`` — the kind's half of the session's closed event vocabulary.

An event that reports an engine frame carries its ``frame_id``, the engine's own id, opaque to the
platform. Two report none: an ``error`` of a failure that came from no frame, and a ``usage`` whose
every figure is ``None``.
"""

from __future__ import annotations

from operator import not_
from typing import Annotated, Any, Final, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class _EventData(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MessageText(_EventData):
    """A message's text so far (a delta) or whole."""

    text: str


class FinalMessage(_EventData):
    """A message's whole text and, where the turn asked for one, its structured value."""

    text: str
    structured: JsonValue | None = None


class EngineToolCall(_EventData):
    """A call of the engine's own tool, run where the engine's tools run; never a bridge call."""

    call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, Any]


class EngineToolResult(_EventData):
    """The end of an engine's own tool call: its ``result`` where ``ok``, else its ``error``."""

    call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    ok: bool
    result: Any = None
    error: str | None = None

    @model_validator(mode="after")
    def _one_outcome(self) -> Self:
        if self.ok and self.error is not None:
            raise ValueError("a tool result that is ok carries no error")
        if not self.ok and not self.error:
            raise ValueError("a tool result that is not ok carries its error")
        return self


class WorkStarted(_EventData):
    """Background work the engine started: its id and a label a person reads."""

    work_id: str = Field(min_length=1)
    label: str


class WorkFinished(_EventData):
    """Background work's end: its output up to the runtime's bound, the whole at ``result_path`` past it."""

    work_id: str = Field(min_length=1)
    ok: bool
    result: str
    result_path: str | None = None


class TurnUsage(_EventData):
    """A turn's (or a work's) figures as the engine reports them; ``None`` where it reported no value."""

    input_tokens: int | None = Field(ge=0)
    output_tokens: int | None = Field(ge=0)
    cost_usd: float | None = Field(ge=0)

    def reports_no_figure(self) -> bool:
        """Whether every figure is ``None``."""
        return self.input_tokens is None and self.output_tokens is None and self.cost_usd is None


class FailureText(_EventData):
    """A failure, with text a person can read."""

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)


class KindFailure(FailureText):
    """The kind's failure: ``fails_turn`` where it is what ends its turn, whose outcome is then this failure.

    Unmarked, the turn goes on after it and may end well. A work's fails no turn, marked or not.
    """

    fails_turn: bool = Field(default=False, exclude_if=not_)


class _KindEventBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    frame_id: str | None = None


class MessageDeltaEvent(_KindEventBase):
    """Part of a message, live-only."""

    event: Literal["message.delta"] = "message.delta"
    data: MessageText


class ReasoningDeltaEvent(_KindEventBase):
    """Part of the model's thinking as the engine streams it, live-only."""

    event: Literal["reasoning.delta"] = "reasoning.delta"
    data: MessageText


class MessageFinalEvent(_KindEventBase):
    """A whole message."""

    event: Literal["message.final"] = "message.final"
    data: FinalMessage


class ToolCallEvent(_KindEventBase):
    """The engine called one of its own tools."""

    event: Literal["tool.call"] = "tool.call"
    data: EngineToolCall


class ToolResultEvent(_KindEventBase):
    """One of the engine's own tool calls ended."""

    event: Literal["tool.result"] = "tool.result"
    data: EngineToolResult


class BackgroundStartedEvent(_KindEventBase):
    """The engine started background work."""

    event: Literal["background.started"] = "background.started"
    data: WorkStarted


class BackgroundFinishedEvent(_KindEventBase):
    """Background work ended."""

    event: Literal["background.finished"] = "background.finished"
    data: WorkFinished


class UsageEvent(_KindEventBase):
    """The figures of a turn, the last event it yields, or of a work since its last ``usage``."""

    event: Literal["usage"] = "usage"
    data: TurnUsage


class ErrorEvent(_KindEventBase):
    """A failure inside a turn or a work."""

    event: Literal["error"] = "error"
    data: KindFailure


def _event_name(event_type: type[_KindEventBase]) -> str:
    return event_type.model_fields["event"].default


def _reports_no_frame(event: _KindEventBase) -> bool:
    if isinstance(event, ErrorEvent):
        return True
    return isinstance(event, UsageEvent) and event.data.reports_no_figure()


#: One event a kind writes: a turn's iterator yields it, a bound runtime's ``emit`` takes it.
KindEvent = Annotated[
    MessageDeltaEvent
    | ReasoningDeltaEvent
    | MessageFinalEvent
    | ToolCallEvent
    | ToolResultEvent
    | BackgroundStartedEvent
    | BackgroundFinishedEvent
    | UsageEvent
    | ErrorEvent,
    Field(discriminator="event"),
]

#: The classes of ``KindEvent``'s union, read from it.
KIND_EVENT_TYPES: Final[tuple[type[_KindEventBase], ...]] = get_args(get_args(KindEvent)[0])

#: The names of the kind's events.
KIND_EVENT_NAMES: Final = frozenset(_event_name(event_type) for event_type in KIND_EVENT_TYPES)


def kind_event_refusal(kind: str, event: object) -> str | None:
    """The refusal of what ``kind`` emitted, or ``None`` for an event of the vocabulary that carries its frame.

    A value that is no ``KindEvent`` is a name outside the vocabulary; an event that reports a frame
    and carries no ``frame_id`` is refused with its own text, a ``usage`` with a figure among them.
    """
    if not isinstance(event, KIND_EVENT_TYPES):
        name = getattr(event, "event", type(event).__name__)
        return f"kind {kind} emitted {name}, which is not in the vocabulary"
    name = _event_name(type(event))
    if event.frame_id is None and not _reports_no_frame(event):
        return f"kind {kind} emitted {name} with no frame_id"
    return None


__all__ = [
    "KIND_EVENT_NAMES",
    "KIND_EVENT_TYPES",
    "BackgroundFinishedEvent",
    "BackgroundStartedEvent",
    "EngineToolCall",
    "EngineToolResult",
    "ErrorEvent",
    "FailureText",
    "FinalMessage",
    "KindEvent",
    "KindFailure",
    "MessageDeltaEvent",
    "MessageFinalEvent",
    "MessageText",
    "ReasoningDeltaEvent",
    "ToolCallEvent",
    "ToolResultEvent",
    "TurnUsage",
    "UsageEvent",
    "WorkFinished",
    "WorkStarted",
    "kind_event_refusal",
]
