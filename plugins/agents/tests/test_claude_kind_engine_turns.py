"""The engine's own turns on the holder's side: the open, the refused open, the bound runtime, the take-up, the ends."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    AcknowledgedTurn,
    BridgeCallResult,
    EngineOrigin,
    ErrorEvent,
    FinalMessage,
    MessageFinalEvent,
    SessionRuntimeRefusedError,
    TurnRuntime,
    TurnUsage,
    UsageEvent,
)

from tai42_agents.claude_code import ClaudeCodeKind
from tai42_agents.claude_code.engine.protocol import (
    CallFrame,
    EngineEvent,
    EngineTurnFrame,
    EventFrame,
    FiguresFrame,
    TakenFrame,
    TurnDoneFrame,
)
from tai42_agents.claude_code.kind.delivery import ENGINE_ENDED, RELAY_KILLED

from ._kind_engine import HELLO, REFUSED, next_relay, read, send, started
from ._session_runtime_fake import FakeExecHandle, FakeSessionRuntime, FakeTurnRuntime
from ._waits import DEADLINE_SECONDS, let_run, until

pytestmark = pytest.mark.usefixtures("claude_deployment")


def run(scenario: Callable[[ClaudeCodeKind, FakeSessionRuntime], Coroutine[Any, Any, None]]) -> None:
    async def main() -> None:
        await scenario(ClaudeCodeKind(), FakeSessionRuntime())

    asyncio.run(asyncio.wait_for(main(), DEADLINE_SECONDS))


def final(seq: int, turn: int, text: str = "Done") -> EventFrame:
    return EventFrame(seq=seq, turn=turn, event=EngineEvent(name="message.final", data={"text": text}))


def usage(frame_id: str | None, tokens: int | None = None) -> UsageEvent:
    return UsageEvent(data=TurnUsage(input_tokens=tokens, output_tokens=tokens, cost_usd=None), frame_id=frame_id)


async def opened(rt: FakeSessionRuntime, relay: FakeExecHandle, kind: str | None = "timer") -> FakeTurnRuntime:
    """The engine's turn opened for an ``engine_turn`` of seq 1, its ``turn_opened`` read."""
    send(relay, EngineTurnFrame(seq=1, kind=kind))
    assert await read(relay) == {"type": "turn_opened", "seq": 1, "turn": 1}
    return rt.turns[0]


# --- The open -------------------------------------------------------------------------------


@pytest.mark.parametrize("origin_kind", ["peer", None])
@pytest.mark.parametrize("kind", ["task-notification/scheduled-trigger", None])
def test_an_engine_turn_is_opened_with_its_origin_and_its_frames_go_through_its_runtime(
    kind: str | None, origin_kind: str | None
) -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        turn = await opened(rt, relay, kind)
        assert (turn.origin, turn.frame_id) == (EngineOrigin(kind=kind), "life/1")
        turn.bridge.on_call = lambda _: BridgeCallResult(ok=True, result="sent")
        send(
            relay,
            final(2, 1),
            FiguresFrame(seq=3, turn=1, input_tokens=4, output_tokens=4, cost_usd=None),
            CallFrame(seq=4, turn=1, call_id="c1", name="relay_send", arguments={}),
        )
        assert await read(relay) == {"type": "ack", "seq": 2}
        assert await read(relay) == {"type": "call_result", "call_id": "c1", "ok": True, "result": "sent"}
        assert [call.call_id for call in turn.bridge.calls] == ["c1"]
        send(relay, TurnDoneFrame(seq=5, turn=1, origin_kind=origin_kind))
        assert await read(relay) == {"type": "ack", "seq": 5}
        assert turn.events == [MessageFinalEvent(data=FinalMessage(text="Done"), frame_id="life/2"), usage("life/5", 4)]
        assert turn.ended == [origin_kind]
        # The turn ended: its frames are no more its.
        send(relay, CallFrame(seq=6, turn=1, call_id="c2", name="relay_send", arguments={}))
        assert (await read(relay))["error"] == "turn 1 ended"

    run(scenario)


@pytest.mark.parametrize(
    "refusal",
    [
        "a turn is running",
        "turn 4 ended",
        "engine ended before the turn opened",
        "engine turn life/1 was lost with its worker",
        "the engine door's identity cannot be bound: alice carries no live grants",
    ],
)
def test_every_refused_open_is_answered_with_its_text_and_nothing_else(refusal: str) -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        rt.open_turn_refusal = SessionRuntimeRefusedError(refusal)
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        assert await read(relay) == {"type": "turn_opened", "seq": 1, "error": refusal}
        assert (rt.failures, rt.gone, rt.turns) == ([], [], [])

    run(scenario)


def test_an_open_that_fails_on_no_refusal_is_not_answered_and_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    failure = RuntimeError("the platform broke")

    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        rt.open_turn_refusal = failure
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        await until(lambda: caplog.records)
        await let_run(20)
        assert relay.written.empty()
        assert rt.failures == []

    with caplog.at_level(logging.ERROR):
        run(scenario)
    [record] = caplog.records
    assert record.getMessage() == "an engine turn's open failed and is not answered"
    assert record.exc_info is not None
    assert record.exc_info[1] is failure


def test_an_open_runs_beside_the_reading() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        release = asyncio.Event()
        open_turn = rt.open_turn

        async def held_open(origin: EngineOrigin, frame_id: str) -> TurnRuntime:
            await release.wait()
            return await open_turn(origin, frame_id)

        rt.open_turn = held_open  # type: ignore[method-assign]
        send(relay, EngineTurnFrame(seq=1, kind="timer"), final(2, 7))
        assert await read(relay) == {"type": "ack", "seq": 2}
        release.set()
        assert await read(relay) == {"type": "turn_opened", "seq": 1, "turn": 1}

    run(scenario)


def test_a_stop_of_an_engine_turn_names_it() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        await opened(rt, relay)
        stopping = asyncio.create_task(holder.interrupt(rt))
        frame = await read(relay)
        assert frame == {"type": "interrupt", "id": frame["id"], "turn": 1}
        send(relay, TakenFrame(id=frame["id"]))
        await stopping

    run(scenario)


# --- The take-up after a lost holder --------------------------------------------------------

ON_ENGINE_TURN_4 = Acknowledged(frame_id="old/9", turn=AcknowledgedTurn(turn=4, frame_id="old/2"), asks=[])


@pytest.mark.parametrize("runs", [True, False])
def test_the_engine_turn_the_log_holds_open_is_taken_up_through_its_frames_open(runs: bool) -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        rt.next_turn = 4
        attaching = asyncio.create_task(holder.attach(rt, ON_ENGINE_TURN_4))
        relay = await next_relay(rt)
        send(relay, replace(HELLO, state="mid_turn", turn=4) if runs else HELLO, final(10, 4))
        assert await attaching == ("mid_turn" if runs else "idle")
        [turn] = rt.turns
        assert (turn.turn, turn.origin, turn.frame_id) == (4, EngineOrigin(kind=None), "old/2")
        assert (await read(relay))["type"] == "attach"
        assert await read(relay) == {"type": "ack", "seq": 10}
        assert turn.events == ([MessageFinalEvent(data=FinalMessage(text="Done"), frame_id="life/10")] if runs else [])

    run(scenario)


# --- The ends of the relays inside an engine turn -------------------------------------------


@pytest.mark.parametrize("figures", [True, False])
def test_the_engines_end_ends_the_engine_turn_with_its_usage(figures: bool) -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        turn = await opened(rt, relay)
        if figures:
            send(relay, FiguresFrame(seq=2, turn=1, input_tokens=3, output_tokens=3, cost_usd=None))
        relay.exit(1)
        (await next_relay(rt)).exit(REFUSED)
        await until(lambda: turn.ended)
        assert turn.events == [usage("life/2", 3) if figures else usage(None)]
        assert turn.ended == [None]
        assert (rt.gone, rt.failures) == ([ENGINE_ENDED], [])

    run(scenario)


def test_what_is_no_frame_ends_the_engine_turn_with_its_error() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        turn = await opened(rt, relay)
        relay.send(b"no frame\n")
        await until(lambda: turn.ended)
        [failure, end] = turn.events
        assert isinstance(failure, ErrorEvent)
        assert (failure.data.code, failure.frame_id) == ("engine_protocol", None)
        assert end == usage(None)
        assert rt.failures == []

    run(scenario)


def test_a_killed_relay_is_the_engine_turns_error_and_the_turn_goes_on() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        turn = await opened(rt, relay)
        relay.exit(137, output_truncated=True)
        relay = await next_relay(rt)
        await until(lambda: turn.events)
        [killed] = turn.events
        assert isinstance(killed, ErrorEvent)
        assert (killed.data.code, killed.data.message) == ("relay_killed", RELAY_KILLED)
        assert (await read(relay))["type"] == "attach"
        send(relay, HELLO, TurnDoneFrame(seq=2, turn=1))
        assert await read(relay) == {"type": "ack", "seq": 2}
        assert turn.events[1:] == [usage("life/2")]
        assert (turn.ended, rt.failures) == ([None], [])

    run(scenario)
