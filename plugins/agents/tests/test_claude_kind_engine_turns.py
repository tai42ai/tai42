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
    HoldEnded,
    KindFailure,
    MessageFinalEvent,
    RuntimeRefused,
    TurnRuntime,
)
from tai42_contract.sandbox import SandboxError

from tai42_agents.claude_code import ClaudeCodeKind
from tai42_agents.claude_code.engine.protocol import (
    CallFrame,
    EngineTurnFrame,
    FiguresFrame,
    TakenFrame,
    TurnDoneFrame,
)
from tai42_agents.claude_code.kind.delivery import ENGINE_ENDED, RELAY_KILLED

from ._kind_engine import HELLO, REFUSED, final, next_relay, read, send, started, usage
from ._session_runtime_fake import FakeExecHandle, FakeSessionRuntime, FakeTurnRuntime
from ._waits import DEADLINE_SECONDS, let_run, until

pytestmark = pytest.mark.usefixtures("claude_deployment")


def run(scenario: Callable[[ClaudeCodeKind, FakeSessionRuntime], Coroutine[Any, Any, None]]) -> None:
    async def main() -> None:
        await scenario(ClaudeCodeKind(), FakeSessionRuntime())

    asyncio.run(asyncio.wait_for(main(), DEADLINE_SECONDS))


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
def test_an_open_the_runtime_refuses_is_answered_with_its_text_and_nothing_else(refusal: str) -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        rt.open_turn_refusal = RuntimeRefused(refusal)
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        assert await read(relay) == {"type": "turn_opened", "seq": 1, "error": refusal}
        assert (rt.failures, rt.gone, rt.turns) == ([], [], [])

    run(scenario)


def test_an_open_that_fails_on_no_refusal_ends_the_relays_as_an_act_that_failed() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        rt.open_turn_refusal = RuntimeError("the platform broke")
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        await until(lambda: rt.failures)
        assert rt.failures == [("engine_protocol", "the engine's frames are read no further: the platform broke")]
        assert relay.killed
        assert relay.written.empty()

    run(scenario)


def test_an_open_the_holds_end_cuts_is_answered_nothing() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        rt.open_turn_refusal = HoldEnded("the hold ended")
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        await until(lambda: relay.killed)
        assert (rt.failures, rt.gone, rt.turns) == ([], [], [])
        assert relay.written.empty()

    run(scenario)


@pytest.mark.parametrize("steps_before_the_cut", [0, 1, 5])
def test_an_open_waiting_at_the_holds_end_is_logged_as_the_holds_end(
    caplog: pytest.LogCaptureFixture, steps_before_the_cut: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        waiting = asyncio.Event()

        async def cut_open(origin: EngineOrigin, frame_id: str) -> TurnRuntime:
            waiting.set()
            await rt.wait_hold_end()
            await let_run(steps_before_the_cut)
            raise HoldEnded("the hold ended")

        monkeypatch.setattr(rt, "open_turn", cut_open)
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        await waiting.wait()
        rt.end_hold()
        await until(lambda: relay.killed)
        await let_run(10)
        assert (rt.failures, rt.gone, rt.turns) == ([], [], [])
        assert relay.written.empty()

    with caplog.at_level(logging.INFO):
        run(scenario)
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []
    assert "the engine's relay ended with the session's hold: the hold ended" in caplog.messages


def test_an_open_runs_beside_the_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        release = asyncio.Event()
        open_turn = rt.open_turn

        async def held_open(origin: EngineOrigin, frame_id: str) -> TurnRuntime:
            await release.wait()
            return await open_turn(origin, frame_id)

        monkeypatch.setattr(rt, "open_turn", held_open)
        send(relay, EngineTurnFrame(seq=1, kind="timer"), final(2, 7))
        assert await read(relay) == {"type": "ack", "seq": 2}
        release.set()
        assert await read(relay) == {"type": "turn_opened", "seq": 1, "turn": 1}

    run(scenario)


@pytest.mark.parametrize("engine_lives", [True, False])
def test_a_turn_opened_once_its_relays_ended_is_ended_at_once_and_refused_to_an_engine_that_lives(
    engine_lives: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        opening, release = asyncio.Event(), asyncio.Event()
        open_turn = rt.open_turn

        async def held_open(origin: EngineOrigin, frame_id: str) -> TurnRuntime:
            opening.set()
            await release.wait()
            return await open_turn(origin, frame_id)

        monkeypatch.setattr(rt, "open_turn", held_open)
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        await opening.wait()
        if engine_lives:
            relay.send(b"no frame\n")
            await until(lambda: rt.failures)
        else:
            relay.exit(1)
            (await next_relay(rt)).exit(REFUSED)
            await until(lambda: rt.gone)
        release.set()
        await until(lambda: rt.turns and rt.turns[0].ended)
        assert rt.turns[0].events == [usage(None)]
        starting = asyncio.create_task(holder.start(rt))
        later = await next_relay(rt)
        send(later, replace(HELLO, unanswered=["life/1"]) if engine_lives else replace(HELLO, engine_id="next"))
        await starting
        assert (await read(later))["held"] == (["life/1"] if engine_lives else [])
        if engine_lives:
            assert await read(later) == {"type": "turn_opened", "seq": 1, "error": "turn 1 ended"}
        await let_run(10)
        assert later.written.empty()

    run(scenario)


def test_the_end_of_an_engine_turn_the_engine_had_not_read_the_number_of_refuses_it_at_the_next_join() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        turn = await opened(rt, relay)
        relay.send(b"no frame\n")
        await until(lambda: turn.ended)
        starting = asyncio.create_task(holder.start(rt))
        later = await next_relay(rt)
        send(later, replace(HELLO, unanswered=["life/1"]))
        await starting
        assert (await read(later))["held"] == ["life/1"]
        assert await read(later) == {"type": "turn_opened", "seq": 1, "error": "turn 1 ended"}
        await let_run(10)
        assert later.written.empty()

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


class TurnOfTheHold(FakeTurnRuntime):
    """A turn's runtime that reaches its hold's runtime, as the platform's does through its holder."""

    def __init__(self, rt: FakeSessionRuntime, turn: FakeTurnRuntime) -> None:
        super().__init__(turn.turn, turn.origin, turn.frame_id)
        self.rt = rt


class EndedHold(FakeSessionRuntime):
    """A hold that ends during the attach: its ``fail`` is refused; its turns' runtimes reach it."""

    async def open_turn(self, origin: EngineOrigin, frame_id: str) -> FakeTurnRuntime:
        return TurnOfTheHold(self, await super().open_turn(origin, frame_id))

    async def fail(self, code: str, message: str) -> None:
        raise HoldEnded("the hold ended")


def test_an_attach_that_fails_leaves_nothing_once_its_hold_ends() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        rt.next_turn = 4
        rt.sandbox.start_error = SandboxError("the exec could not start")
        with pytest.raises(HoldEnded, match=r"^the hold ended$"):
            await holder.attach(rt, ON_ENGINE_TURN_4)
        rt.end_hold()
        await until(lambda: rt not in holder._holds)

    async def main() -> None:
        await scenario(ClaudeCodeKind(), EndedHold())

    asyncio.run(asyncio.wait_for(main(), DEADLINE_SECONDS))


def test_an_engine_turn_whose_origin_kind_is_refused_at_its_end_ends_with_the_refusal_as_its_error() -> None:
    async def scenario(holder: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(holder, rt)
        turn = await opened(rt, relay, None)
        turn.end_refusal = RuntimeRefused("the turn's origin kind cannot be recorded")
        send(relay, TurnDoneFrame(seq=2, turn=1, origin_kind="peer"))
        assert await read(relay) == {"type": "ack", "seq": 2}
        [reported, failure] = turn.events
        assert reported == usage("life/2")
        assert isinstance(failure, ErrorEvent)
        assert failure.data == KindFailure(
            code="engine_protocol", message="the turn's origin kind cannot be recorded", fails_turn=False
        )
        assert (turn.ended, rt.failures) == ([None], [])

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
        assert turn.events == [usage(None, 3 if figures else None)]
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
        assert (failure.data.code, failure.data.fails_turn, failure.frame_id) == ("engine_protocol", True, None)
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
        assert killed.data == KindFailure(code="relay_killed", message=RELAY_KILLED)
        assert (await read(relay))["type"] == "attach"
        send(relay, HELLO, TurnDoneFrame(seq=2, turn=1))
        assert await read(relay) == {"type": "ack", "seq": 2}
        assert turn.events[1:] == [usage("life/2")]
        assert (turn.ended, rt.failures) == ([None], [])

    run(scenario)
