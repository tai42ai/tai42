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
    FinalMessage,
    KindEvent,
    KindFailure,
    MessageFinalEvent,
    MessageText,
    ReasoningDeltaEvent,
    ResolvedAttachment,
    ResolvedInput,
    ToolResultEvent,
    TurnUsage,
    UnseenLine,
    UsageEvent,
    kind_event_refusal,
)
from tai42_contract.interactions import MediaKind
from tai42_contract.interactions.models.response import AskAnswer

_EVENTS: TypeAdapter[KindEvent] = TypeAdapter(KindEvent)


def test_the_vocabulary_is_the_rows_marked_kind() -> None:
    assert (
        frozenset(
            {
                "message.delta",
                "reasoning.delta",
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


def test_a_reasoning_delta_is_a_piece_of_text_of_a_frame() -> None:
    event = _EVENTS.validate_python({"event": "reasoning.delta", "frame_id": "f-2", "data": {"text": "weighing"}})
    assert event == ReasoningDeltaEvent(frame_id="f-2", data=MessageText(text="weighing"))
    assert kind_event_refusal("neutral", event) is None
    assert (
        kind_event_refusal("neutral", ReasoningDeltaEvent(data=MessageText(text="weighing")))
        == "kind neutral emitted reasoning.delta with no frame_id"
    )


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
    assert kind_event_refusal("neutral", ErrorEvent(data=KindFailure(code="transport", message="gone"))) is None


@pytest.mark.parametrize(
    ("said", "dumped"),
    [
        pytest.param({}, {}, id="unsaid"),
        pytest.param({"fails_turn": False}, {}, id="goes on"),
        pytest.param({"fails_turn": True}, {"fails_turn": True}, id="fails its turn"),
    ],
)
def test_an_error_names_that_it_fails_its_turn_only_where_it_does(
    said: dict[str, bool], dumped: dict[str, bool]
) -> None:
    failure = {"code": "transport", "message": "gone"}
    event = _EVENTS.validate_python({"event": "error", "data": {**failure, **said}})
    assert isinstance(event, ErrorEvent)
    assert event.data.fails_turn is bool(dumped)
    assert event.data.model_dump(mode="json") == {**failure, **dumped}


@pytest.mark.parametrize(
    "figures",
    [
        {"input_tokens": None, "output_tokens": None, "cost_usd": None},
        {"input_tokens": 3, "output_tokens": None, "cost_usd": None},
        {"input_tokens": None, "output_tokens": 0, "cost_usd": None},
        {"input_tokens": None, "output_tokens": None, "cost_usd": 0.01},
    ],
)
def test_a_usage_of_a_turn_no_frame_ended_carries_no_frame_and_is_admitted(figures: dict[str, float | None]) -> None:
    usage = UsageEvent(data=TurnUsage.model_validate(figures))
    assert kind_event_refusal("neutral", usage) is None


def test_a_usage_of_a_frame_carries_each_figure_or_null() -> None:
    usage = UsageEvent(frame_id="f-2", data=TurnUsage(input_tokens=5, output_tokens=None, cost_usd=None))
    assert kind_event_refusal("neutral", usage) is None
    assert usage.data.model_dump() == {"input_tokens": 5, "output_tokens": None, "cost_usd": None}


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens", "cost_usd"])
def test_a_negative_usage_figure_is_refused(field: str) -> None:
    figures: dict[str, float | None] = {"input_tokens": None, "output_tokens": None, "cost_usd": None, field: -1}
    with pytest.raises(ValidationError, match=field):
        TurnUsage.model_validate(figures)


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
    assert AskWithdrawn(cause="engine gone").cause == "engine gone"
    with pytest.raises(ValidationError):
        outcomes.validate_python({"outcome": "withdrawn", "cause": "bored"})


def test_a_resolved_input_carries_its_turn_s_text_and_attachments_or_a_taken_up_turn_s_number_alone() -> None:
    assert ResolvedInput(turn=1, text="hi").attachments == []
    assert (
        ResolvedInput(
            turn=1,
            attachments=[
                ResolvedAttachment(
                    path="/workspace/.inbox/1/a.pdf", media_type="application/pdf", kind=MediaKind.DOCUMENT
                )
            ],
        ).text
        is None
    )
    taken_up = ResolvedInput(turn=3)
    assert (taken_up.text, taken_up.attachments) == (None, [])


def test_a_resolved_input_carries_the_number_of_the_turn_its_input_started() -> None:
    assert ResolvedInput(turn=4, text="hi").turn == 4
    with pytest.raises(ValidationError):
        ResolvedInput(turn=0, text="hi")
    with pytest.raises(ValidationError):
        ResolvedInput.model_validate({"text": "hi"})


def test_a_resolved_input_s_unseen_is_the_thread_s_lines_as_role_content_and_attachments() -> None:
    resolved = ResolvedInput.model_validate(
        {
            "turn": 1,
            "text": "hi",
            "unseen": [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}],
        }
    )
    assert resolved.unseen == [UnseenLine(role="user", content="earlier"), UnseenLine(role="assistant", content="ok")]
    assert ResolvedInput(turn=1).unseen == []
    with pytest.raises(ValidationError):
        ResolvedInput.model_validate({"turn": 1, "unseen": [{"record_id": "m-1", "role": "user", "content": "hi"}]})
    with pytest.raises(ValidationError):
        ResolvedInput.model_validate({"turn": 1, "unseen": [{"role": "user", "text": "hi"}]})


def test_an_unseen_line_carries_its_files_as_the_input_carries_its_own() -> None:
    line = UnseenLine.model_validate(
        {
            "role": "user",
            "content": "the photo",
            "attachments": [{"path": ".inbox/2/p.jpg", "media_type": "image/jpeg", "kind": "image"}],
        }
    )
    assert line.attachments == [
        ResolvedAttachment(path=".inbox/2/p.jpg", media_type="image/jpeg", kind=MediaKind.IMAGE)
    ]
    assert UnseenLine(role="assistant", content="ok").attachments == []
    with pytest.raises(ValidationError):
        UnseenLine.model_validate({"role": "user", "content": "x", "attachments": [{"path": ".inbox/2/p.jpg"}]})


def test_a_resolved_attachment_carries_the_platform_s_media_kind() -> None:
    attachment = ResolvedAttachment(path=".inbox/1/a.png", media_type="image/png", kind=MediaKind.IMAGE)
    assert attachment.kind is MediaKind.IMAGE
    with pytest.raises(ValidationError):
        ResolvedAttachment.model_validate({"path": ".inbox/1/a.png", "media_type": "image/png"})


def test_a_resolved_attachment_carries_its_conversion_s_result_as_an_attachment_of_its_own() -> None:
    attachment = ResolvedAttachment.model_validate(
        {
            "path": ".inbox/1/report.pdf",
            "media_type": "application/pdf",
            "kind": "document",
            "converted": {"path": ".inbox/1/report.txt", "media_type": "text/plain", "kind": "document"},
        }
    )
    assert attachment.converted == ResolvedAttachment(
        path=".inbox/1/report.txt", media_type="text/plain", kind=MediaKind.DOCUMENT
    )
    assert attachment.conversion_error is None
    with pytest.raises(ValidationError):
        ResolvedAttachment.model_validate(
            {
                "path": ".inbox/1/report.pdf",
                "media_type": "application/pdf",
                "kind": "document",
                "converted": {"path": ".inbox/1/report.txt"},
            }
        )


def test_a_resolved_attachment_carries_why_its_file_could_not_be_converted() -> None:
    attachment = ResolvedAttachment(
        path=".inbox/1/report.pdf",
        media_type="application/pdf",
        kind=MediaKind.DOCUMENT,
        conversion_error="the file holds no text",
    )
    assert (attachment.converted, attachment.conversion_error) == (None, "the file holds no text")


def test_a_resolved_attachment_no_conversion_was_asked_for_carries_neither_result_nor_error() -> None:
    attachment = ResolvedAttachment(path=".inbox/1/a.png", media_type="image/png", kind=MediaKind.IMAGE)
    assert (attachment.converted, attachment.conversion_error) == (None, None)
