"""A turn's frames as the vocabulary's events: each ``event`` frame's event with its id, and the turn's ``usage``."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    BackgroundFinishedEvent,
    BackgroundStartedEvent,
    EngineOrigin,
    EngineToolCall,
    EngineToolResult,
    ErrorEvent,
    FinalMessage,
    KindFailure,
    MessageDeltaEvent,
    MessageFinalEvent,
    MessageText,
    ReasoningDeltaEvent,
    ResolvedInput,
    ToolCallEvent,
    ToolResultEvent,
    TurnRuntime,
    TurnUsage,
    UsageEvent,
    WorkFinished,
    WorkStarted,
)

from tai42_agents.claude_code import ClaudeCodeKind
from tai42_agents.claude_code.engine.codec import ProtocolFault
from tai42_agents.claude_code.engine.protocol import EngineEvent, EngineTurnFrame, EventFrame, FiguresFrame
from tai42_agents.claude_code.kind.turn_events import TurnFigures, kind_event

from ._kind_engine import final, final_event, read, send, started, usage
from ._session_runtime_fake import FakeSessionRuntime
from ._waits import DEADLINE_SECONDS, until


def event(name: str, data: dict[str, Any]) -> EventFrame:
    return EventFrame(seq=4, turn=2, event=EngineEvent(name=name, data=data))


@pytest.mark.parametrize(
    ("name", "data", "read"),
    [
        ("message.delta", {"text": "Hel"}, MessageDeltaEvent(data=MessageText(text="Hel"))),
        ("reasoning.delta", {"text": "Hm"}, ReasoningDeltaEvent(data=MessageText(text="Hm"))),
        (
            "message.final",
            {"text": "Done", "structured": {"n": 1}},
            MessageFinalEvent(data=FinalMessage(text="Done", structured={"n": 1})),
        ),
        (
            "tool.call",
            {"call_id": "t1", "name": "Bash", "arguments": {"command": "ls"}},
            ToolCallEvent(data=EngineToolCall(call_id="t1", name="Bash", arguments={"command": "ls"})),
        ),
        (
            "tool.result",
            {"call_id": "t1", "name": "Bash", "ok": False, "error": "exit 1"},
            ToolResultEvent(data=EngineToolResult(call_id="t1", name="Bash", ok=False, error="exit 1")),
        ),
        (
            "background.started",
            {"work_id": "w", "label": "Research"},
            BackgroundStartedEvent(data=WorkStarted(work_id="w", label="Research")),
        ),
        (
            "background.finished",
            {"work_id": "w", "ok": True, "result": "found", "result_path": ".tai42/w.txt"},
            BackgroundFinishedEvent(
                data=WorkFinished(work_id="w", ok=True, result="found", result_path=".tai42/w.txt")
            ),
        ),
        (
            "error",
            {"code": "turn_bound", "message": "the turn ended at its bound: error_max_turns"},
            ErrorEvent(data=KindFailure(code="turn_bound", message="the turn ended at its bound: error_max_turns")),
        ),
        (
            "error",
            {"code": "turn_timeout", "message": "it was stopped", "fails_turn": True},
            ErrorEvent(data=KindFailure(code="turn_timeout", message="it was stopped", fails_turn=True)),
        ),
        (
            "usage",
            {"input_tokens": 3, "output_tokens": None, "cost_usd": 0.5},
            UsageEvent(data=TurnUsage(input_tokens=3, output_tokens=None, cost_usd=0.5)),
        ),
    ],
)
def test_each_event_of_the_vocabulary_is_read_with_its_frames_id(name: str, data: dict[str, Any], read: Any) -> None:
    assert kind_event(event(name, data), "life/4") == read.model_copy(update={"frame_id": "life/4"})


@pytest.mark.parametrize(
    ("name", "data"),
    [("bridge.call", {"name": "relay_send"}), ("message.final", {"words": "Done"}), ("tool.result", {"ok": True})],
)
def test_an_event_the_vocabulary_refuses_is_a_protocol_fault(name: str, data: dict[str, Any]) -> None:
    with pytest.raises(ProtocolFault) as fault:
        kind_event(event(name, data), "life/4")
    assert str(fault.value) == f"an event the vocabulary refuses: {fault.value.read.decode()}"
    assert fault.value.read.decode().startswith(f'{{"event": "{name}"')


def figures(seq: int, turn: int = 2, *, tokens: int | None = None, cost: float | None = None) -> FiguresFrame:
    return FiguresFrame(seq=seq, turn=turn, input_tokens=tokens, output_tokens=tokens, cost_usd=cost)


def test_the_usage_at_turn_done_sums_each_figure_its_frames_carry_under_turn_dones_id() -> None:
    held = TurnFigures()
    held.hold(figures(3, tokens=10, cost=0.25))
    held.hold(figures(5, tokens=None, cost=0.5))
    held.hold(figures(6, tokens=4))
    assert held.usage_at_done(2, "life/7") == usage("life/7", 14, 0.75)


def test_a_figure_no_frame_carries_is_none() -> None:
    held = TurnFigures()
    held.hold(figures(3, cost=0.25))
    assert held.usage_at_done(2, "life/4") == usage("life/4", None, 0.25)
    assert held.usage_at_done(3, "life/9") == usage("life/9")


def test_a_frame_presented_again_is_summed_once_and_the_turns_figures_are_let_go_at_its_end() -> None:
    held = TurnFigures()
    for _ in range(3):
        held.hold(figures(3, tokens=10, cost=0.25))
    held.hold(figures(8, turn=9, tokens=1))
    assert held.usage_at_done(2, "life/4") == usage("life/4", 10, 0.25)
    assert held.usage_at_done(2, "life/5") == usage("life/5")
    assert held.usage_at_done(9, "life/10") == usage("life/10", 1)


def test_the_usage_at_an_end_with_no_turn_done_carries_no_frames_id() -> None:
    held = TurnFigures()
    held.hold(figures(6, tokens=2))
    held.hold(figures(3, tokens=1))
    assert held.usage_at_end(2) == usage(None, 3)
    assert held.usage_at_end(2) == usage(None)


@pytest.mark.usefixtures("claude_deployment")
def test_a_turn_whose_event_is_written_as_an_act_fails_ends_with_that_failure_and_its_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        kind, rt = ClaudeCodeKind(), FakeSessionRuntime()
        opening, release = asyncio.Event(), asyncio.Event()

        async def failing_open(origin: EngineOrigin, frame_id: str) -> TurnRuntime:
            opening.set()
            await release.wait()
            raise RuntimeError("the database is down")

        monkeypatch.setattr(rt, "open_turn", failing_open)
        relay = await started(kind, rt)
        events = aiter(kind.turn(rt, ResolvedInput(turn=2, text="Go")))
        first = asyncio.ensure_future(anext(events))
        assert (await read(relay))["type"] == "turn"
        send(relay, EngineTurnFrame(seq=1, kind="timer"), figures(2, tokens=5, cost=0.5), final(3, 2))
        assert await first == final_event("Done", "life/3")
        await opening.wait()
        # The platform still writes the event, so the reading waits on it as it is cancelled.
        release.set()
        await until(lambda: relay.killed)
        message = "the engine's frames are read no further: the database is down"
        assert [event async for event in events] == [
            ErrorEvent(data=KindFailure(code="engine_protocol", message=message, fails_turn=True)),
            usage(None, 5, 0.5),
        ]
        assert rt.failures == []

    asyncio.run(asyncio.wait_for(scenario(), DEADLINE_SECONDS))
