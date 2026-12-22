"""The engine protocol's frames: the two tables, the kept ones, and the members that go together."""

from __future__ import annotations

from collections.abc import Callable
from typing import get_args

import pytest

from tai42_agents.claude_code.engine.protocol import (
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    CallFrame,
    CallResultFrame,
    CredentialsFrame,
    DescribeFrame,
    DescribeResultFrame,
    DownFrame,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FiguresFrame,
    HelloFrame,
    InterruptFrame,
    KeptDownFrame,
    KeptUpFrame,
    RewindFrame,
    RewindResultFrame,
    ShutdownFrame,
    ShutdownResultFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
    UpFrame,
)


def test_the_two_tables_hold_their_frames() -> None:
    assert {frame.type for frame in get_args(DownFrame)} == {
        "start",
        "attach",
        "turn",
        "interrupt",
        "answer",
        "call_result",
        "describe_result",
        "ack",
        "ask_raised",
        "credentials",
        "turn_opened",
        "rewind",
        "shutdown",
    }
    assert {frame.type for frame in get_args(UpFrame)} == {
        "hello",
        "event",
        "ask",
        "call",
        "engine_turn",
        "describe",
        "figures",
        "turn_done",
        "fail",
        "taken",
        "rewind_result",
        "shutdown_result",
        "relay_end",
        "fatal",
    }


def test_the_kept_frames_are_those_a_side_presents_again() -> None:
    kept_down = {frame for frame in get_args(DownFrame) if issubclass(frame, KeptDownFrame)}
    kept_up = {frame for frame in get_args(UpFrame) if issubclass(frame, KeptUpFrame)}
    assert kept_down == {TurnFrame, InterruptFrame, AnswerFrame, CredentialsFrame, RewindFrame, ShutdownFrame}
    assert kept_up == {
        EventFrame,
        AskFrame,
        CallFrame,
        EngineTurnFrame,
        DescribeFrame,
        FiguresFrame,
        TurnDoneFrame,
        FailFrame,
    }


@pytest.mark.parametrize(
    ("build", "rule"),
    [
        (lambda: AnswerFrame(id="d", ask_id="a", outcome="answered"), "an answer goes with the outcome answered"),
        (lambda: AnswerFrame(id="d", ask_id="a", outcome="expired", answer=None), "an answer goes with the outcome"),
        (lambda: AnswerFrame(id="d", ask_id="a", outcome="withdrawn"), "a cause goes with the outcome withdrawn"),
        (lambda: AnswerFrame(id="d", ask_id="a", outcome="expired", cause="c"), "a cause goes with the outcome"),
        (lambda: CallResultFrame(call_id="c", ok=False, result=1, error="e"), "a result goes with a call that is ok"),
        (lambda: CallResultFrame(call_id="c", ok=False), "an error goes with a call that is not ok"),
        (lambda: DescribeResultFrame(name="n"), "a describe_result carries a definition or an error"),
        (lambda: AskRaisedFrame(seq=1, ask_id="a", error="e"), "an ask_raised carries an ask_id or an error"),
        (lambda: TurnOpenedFrame(seq=1), "a turn_opened carries a turn or an error"),
        (
            lambda: HelloFrame(engine_id="e", sdk_version="1", state="mid_turn", unanswered=[]),
            "a turn goes with the state mid_turn",
        ),
        (lambda: RewindResultFrame(id="d"), "a rewind_result carries files_restored or an error"),
        (lambda: ShutdownResultFrame(id="d"), "a shutdown_result carries ok or errors"),
        (lambda: ShutdownResultFrame(id="d", errors=[]), "a shutdown_result's errors name at least one"),
    ],
)
def test_a_frame_of_members_that_do_not_go_together_is_refused(build: Callable[[], object], rule: str) -> None:
    with pytest.raises(ValueError, match=rule):
        build()
