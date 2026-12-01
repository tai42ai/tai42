"""The kind's events: the closed vocabulary, each event's data, and the frame refusal."""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from tai42_contract.agent_kinds import (
    KIND_EVENT_NAMES,
    AskAnswered,
    AskExpired,
    AskOutcome,
    AskWithdrawn,
    EngineToolResult,
    ErrorEvent,
    FailureText,
    FinalMessage,
    KindEvent,
    MessageFinalEvent,
    ResolvedAttachment,
    ResolvedInput,
    ToolResultEvent,
    UsageEvent,
    kind_event_refusal,
)
from tai42_contract.interactions.models.response import AskAnswer

_EVENTS: TypeAdapter[KindEvent] = TypeAdapter(KindEvent)


def test_the_vocabulary_is_the_rows_marked_kind() -> None:
    assert (
        frozenset(
            {
                "message.delta",
                "message.final",
                "tool.call",
                "tool.result",
                "background.started",
                "background.finished",
                "usage",
                "error",
            }
        )
        == KIND_EVENT_NAMES
    )


def test_an_event_parses_by_its_name() -> None:
    event = _EVENTS.validate_python(
        {"event": "usage", "frame_id": "f-9", "data": {"input_tokens": 3, "output_tokens": 4, "cost_usd": 0.01}}
    )
    assert isinstance(event, UsageEvent)
    assert event.frame_id == "f-9"


def test_a_name_outside_the_vocabulary_does_not_parse() -> None:
    with pytest.raises(ValidationError):
        _EVENTS.validate_python({"event": "thought", "frame_id": "f", "data": {}})


def test_an_event_of_a_frame_with_its_frame_id_is_accepted() -> None:
    assert kind_event_refusal("neutral", MessageFinalEvent(frame_id="f-1", data=FinalMessage(text="done"))) is None


def test_an_event_of_a_frame_without_its_frame_id_is_refused() -> None:
    assert (
        kind_event_refusal("neutral", MessageFinalEvent(data=FinalMessage(text="done")))
        == "kind neutral emitted message.final with no frame_id"
    )


def test_an_error_from_no_frame_carries_none() -> None:
    assert kind_event_refusal("neutral", ErrorEvent(data=FailureText(code="transport", message="gone"))) is None


def test_a_value_outside_the_vocabulary_is_refused_by_its_name() -> None:
    class _Thought:
        event = "thought"

    assert kind_event_refusal("neutral", _Thought()) == "kind neutral emitted thought, which is not in the vocabulary"


def test_a_tool_result_carries_its_result_or_its_error() -> None:
    ok = ToolResultEvent.model_validate(
        {"frame_id": "f", "data": {"call_id": "c", "name": "t", "ok": True, "result": 1}}
    )
    assert ok.data.result == 1
    with pytest.raises(ValidationError, match="carries its error"):
        EngineToolResult(call_id="c", name="t", ok=False)
    with pytest.raises(ValidationError, match="carries no error"):
        EngineToolResult(call_id="c", name="t", ok=True, error="x")


def test_an_ask_outcome_is_read_by_its_outcome() -> None:
    outcomes: TypeAdapter[AskOutcome] = TypeAdapter(AskOutcome)
    answer = AskAnswer(answer="yes", reply_to=None, params=None)
    assert isinstance(outcomes.validate_python({"outcome": "answered", "answer": answer}), AskAnswered)
    assert isinstance(outcomes.validate_python({"outcome": "expired"}), AskExpired)
    withdrawn = outcomes.validate_python({"outcome": "withdrawn", "cause": "worker lost"})
    assert isinstance(withdrawn, AskWithdrawn)
    with pytest.raises(ValidationError):
        outcomes.validate_python({"outcome": "withdrawn", "cause": "bored"})


def test_a_resolved_input_carries_text_or_attachments() -> None:
    assert ResolvedInput(text="hi").attachments == []
    assert (
        ResolvedInput(
            attachments=[ResolvedAttachment(path="/workspace/.inbox/1/a.pdf", media_type="application/pdf")]
        ).text
        is None
    )
    with pytest.raises(ValidationError, match="carries text or attachments"):
        ResolvedInput()
