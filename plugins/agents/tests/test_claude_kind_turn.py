"""The input's turn on the holder's side: its frame, its events and usage, its stop, an ask's end, and each end."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    AcknowledgedTurn,
    AskAnswered,
    AskExpired,
    AskOutcome,
    AskWithdrawn,
    BackgroundStartedEvent,
    BridgeCallResult,
    BridgeTool,
    BridgeToolDefinition,
    ErrorEvent,
    FailureText,
    FinalMessage,
    KindEvent,
    MessageFinalEvent,
    ResolvedAttachment,
    ResolvedInput,
    TurnUsage,
    UsageEvent,
    WorkStarted,
)
from tai42_contract.interactions.models.media import MediaKind
from tai42_contract.interactions.models.response import AskAnswer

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
from tai42_agents.claude_code.kind.delivery import ENGINE_ENDED, RELAY_KILLED, DeliveryEndedError

from ._kind_engine import HELLO, REFUSED, next_relay, read, send, started
from ._session_runtime_fake import FakeExecHandle, FakeSessionRuntime, FakeToolBridge, FakeWorkRuntime
from ._waits import DEADLINE_SECONDS, let_run, until

pytestmark = pytest.mark.usefixtures("claude_deployment")

TOOL = BridgeToolDefinition(name="relay_send", description="Send an event", schema={"type": "object"})


class HeldBridge(FakeToolBridge):
    """A bridge whose calls end once ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def call(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> BridgeCallResult:
        result = await super().call(call_id, tool, arguments)
        await self.release.wait()
        return result


def run(scenario: Callable[[ClaudeCodeKind, FakeSessionRuntime], Coroutine[Any, Any, None]]) -> None:
    async def main() -> None:
        await scenario(ClaudeCodeKind(), FakeSessionRuntime(tools=[TOOL]))

    asyncio.run(asyncio.wait_for(main(), DEADLINE_SECONDS))


def final(seq: int, text: str, turn: int = 3) -> EventFrame:
    return EventFrame(seq=seq, turn=turn, event=EngineEvent(name="message.final", data={"text": text}))


def final_event(text: str, frame_id: str) -> MessageFinalEvent:
    return MessageFinalEvent(data=FinalMessage(text=text), frame_id=frame_id)


def usage(frame_id: str | None, tokens: int | None = None, cost: float | None = None) -> UsageEvent:
    return UsageEvent(data=TurnUsage(input_tokens=tokens, output_tokens=tokens, cost_usd=cost), frame_id=frame_id)


def error(code: str, message: str) -> ErrorEvent:
    return ErrorEvent(data=FailureText(code=code, message=message))


async def turn(kind: ClaudeCodeKind, rt: FakeSessionRuntime, relay: FakeExecHandle) -> AsyncIterator[KindEvent]:
    """Turn 3 begun, its ``turn`` frame read."""
    events = aiter(kind.turn(rt, ResolvedInput(turn=3, text="Go")))
    first = asyncio.ensure_future(anext(events))
    assert (await read(relay))["type"] == "turn"
    return _first_then(first, events)


async def _first_then(first: asyncio.Future[KindEvent], events: AsyncIterator[KindEvent]) -> AsyncIterator[KindEvent]:
    try:
        yield await first
    except StopAsyncIteration:
        return
    async for event in events:
        yield event


async def acks(relay: FakeExecHandle, count: int) -> list[int]:
    return [(await read(relay))["seq"] for _ in range(count)]


# --- A turn ---------------------------------------------------------------------------------


def test_a_turn_sends_its_input_and_gives_its_events_each_acknowledged_once_the_next_is_asked_for() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        image = ResolvedAttachment(path=".inbox/3/a.png", media_type="image/png", kind=MediaKind.IMAGE)
        events = aiter(kind.turn(rt, ResolvedInput(turn=3, text="Look", attachments=[image])))
        first = asyncio.ensure_future(anext(events))
        frame = await read(relay)
        assert frame == {
            "type": "turn",
            "id": frame["id"],
            "turn": 3,
            "input": {
                "text": "Look",
                "attachments": [{"path": ".inbox/3/a.png", "media_type": "image/png", "kind": "image"}],
            },
            "reach": [{"name": "relay_send", "description": "Send an event"}],
        }
        send(
            relay,
            final(1, "Seen"),
            FiguresFrame(seq=2, turn=3, input_tokens=5, output_tokens=5, cost_usd=0.5),
            TurnDoneFrame(seq=3, turn=3),
        )
        assert await first == final_event("Seen", "life/1")
        await let_run(20)
        assert relay.written.empty()
        assert await anext(events) == usage("life/3", 5, 0.5)
        assert await acks(relay, 1) == [1]
        with pytest.raises(StopAsyncIteration):
            await anext(events)
        assert await acks(relay, 1) == [3]

    run(scenario)


ON_TURN_4 = Acknowledged(frame_id="life/9", turn=AcknowledgedTurn(turn=4, frame_id=None), asks=[])


def test_the_turn_an_attach_found_running_is_gone_on_with_and_a_turn_after_it_is_sent() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        attaching = asyncio.create_task(kind.attach(rt, ON_TURN_4))
        relay = await next_relay(rt)
        hello = replace(HELLO, state="mid_turn", turn=4)
        # Its frames come before the platform asks for the turn.
        send(relay, hello, final(10, "Done", turn=4), TurnDoneFrame(seq=11, turn=4))
        assert await attaching == "mid_turn"
        assert (await read(relay))["type"] == "attach"
        events = [event async for event in kind.turn(rt, ResolvedInput(turn=4))]
        assert events == [final_event("Done", "life/10"), usage("life/11")]
        assert await acks(relay, 2) == [10, 11]
        next_turn = aiter(kind.turn(rt, ResolvedInput(turn=5, text="Next")))
        waiting = asyncio.ensure_future(anext(next_turn))
        assert (await read(relay))["turn"] == 5
        waiting.cancel()

    run(scenario)


def test_a_turn_the_platform_closes_after_taking_an_event_lets_the_engine_be_read_on() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = kind.turn(rt, ResolvedInput(turn=3, text="Go"))
        assert isinstance(events, AsyncGenerator)
        first = asyncio.ensure_future(anext(events))
        assert (await read(relay))["type"] == "turn"
        send(relay, final(1, "Half"))
        assert await first == final_event("Half", "life/1")
        await events.aclose()
        assert await acks(relay, 1) == [1]
        send(relay, TurnDoneFrame(seq=2, turn=3))
        assert await acks(relay, 1) == [2]
        next_turn = aiter(kind.turn(rt, ResolvedInput(turn=4, text="Next")))
        waiting = asyncio.ensure_future(anext(next_turn))
        assert (await read(relay))["turn"] == 4
        send(relay, final(3, "Done", turn=4))
        assert await waiting == final_event("Done", "life/3")

    run(scenario)


class ListingFails(FakeToolBridge):
    async def list(self) -> Sequence[BridgeTool]:
        raise RuntimeError("listing failed")


def test_a_turn_whose_frame_is_never_sent_is_no_open_turn() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        bridge, rt._bridge = rt._bridge, ListingFails()
        with pytest.raises(RuntimeError, match=r"^listing failed$"):
            await anext(aiter(kind.turn(rt, ResolvedInput(turn=3, text="Go"))))
        rt._bridge = bridge
        rt.next_turn = 4
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        assert await read(relay) == {"type": "turn_opened", "seq": 1, "turn": 4}
        stopping = asyncio.create_task(kind.interrupt(rt))
        frame = await read(relay)
        assert (frame["type"], frame["turn"]) == ("interrupt", 4)
        stopping.cancel()
        relay.exit(1)
        (await next_relay(rt)).exit(REFUSED)
        [engine_turn] = rt.turns
        await until(lambda: engine_turn.ended)
        assert engine_turn.events == [usage(None)]

    run(scenario)


def test_a_turn_with_no_relay_open_is_refused() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        with pytest.raises(RuntimeError, match=r"^the engine's relay is not open$"):
            await anext(aiter(kind.turn(rt, ResolvedInput(turn=1, text="Go"))))

    run(scenario)


# --- What rides a turn ----------------------------------------------------------------------


def test_a_works_events_go_through_its_binding_kept_from_its_first_frame(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        work = rt.works["w"] = FakeWorkRuntime("w")
        data = {"work_id": "w", "label": "Research"}
        started_event = EngineEvent(name="background.started", data=data)
        send(relay, EventFrame(seq=1, turn=2, work_id="w", event=started_event))
        assert await acks(relay, 1) == [1]
        # The platform closed the work: its refusal is the platform's to write, through the binding.
        del rt.works["w"]
        send(relay, EventFrame(seq=2, turn=2, work_id="w", event=started_event))
        send(relay, EventFrame(seq=3, turn=2, work_id="x", event=started_event))
        assert await acks(relay, 2) == [2, 3]
        started_work = BackgroundStartedEvent(data=WorkStarted(**data), frame_id="life/1")
        assert work.events == [started_work, started_work.model_copy(update={"frame_id": "life/2"})]

    with caplog.at_level(logging.WARNING):
        run(scenario)
    assert [record.getMessage() for record in caplog.records] == [
        "session session-1: life/3 dropped: work x is not open"
    ]


def test_frames_of_a_turn_that_is_not_running_are_acknowledged_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        send(relay, final(1, "Late", turn=7), TurnDoneFrame(seq=2, turn=7))
        assert await acks(relay, 2) == [1, 2]

    with caplog.at_level(logging.WARNING):
        run(scenario)
    assert [record.getMessage() for record in caplog.records] == [
        "session session-1: life/1 dropped: turn 7 is not running",
        "session session-1: life/2 dropped: turn 7 is not running",
    ]


def test_a_call_runs_on_the_session_for_its_running_turn_and_is_refused_for_another() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = await turn(kind, rt, relay)
        rt.bridge.on_call = lambda _: BridgeCallResult(ok=True, result="sent")
        send(relay, CallFrame(seq=1, turn=3, call_id="c1", name="relay_send", arguments={}))
        assert await read(relay) == {"type": "call_result", "call_id": "c1", "ok": True, "result": "sent"}
        send(relay, CallFrame(seq=2, turn=9, call_id="c2", name="relay_send", arguments={}))
        assert await read(relay) == {"type": "call_result", "call_id": "c2", "ok": False, "error": "turn 9 ended"}
        send(relay, TurnDoneFrame(seq=3, turn=3))
        assert [event async for event in events] == [usage("life/3")]

    run(scenario)


# --- The stop and an ask's end --------------------------------------------------------------


def test_a_stop_waits_for_the_turns_calls_then_returns_once_the_engine_took_it() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        await kind.interrupt(rt)
        bridge = rt._bridge = HeldBridge()
        events = await turn(kind, rt, relay)
        send(relay, CallFrame(seq=1, turn=3, call_id="c1", name="relay_send", arguments={}))
        await until(lambda: bridge.calls)
        stopping = asyncio.create_task(kind.interrupt(rt))
        await let_run(20)
        assert relay.written.empty()
        bridge.release.set()
        assert (await read(relay))["type"] == "call_result"
        frame = await read(relay)
        assert frame == {"type": "interrupt", "id": frame["id"], "turn": 3}
        await let_run(20)
        assert not stopping.done()
        send(relay, TakenFrame(id=frame["id"]))
        await stopping
        send(relay, TurnDoneFrame(seq=2, turn=3))
        assert [event async for event in events] == [usage("life/2")]

    run(scenario)


ANSWER = AskAnswer(answer={"decision": "allow"}, reply_to=None, params=None)


@pytest.mark.parametrize(
    ("outcome", "told"),
    [
        (AskAnswered(answer=ANSWER), {"outcome": "answered", "answer": {"decision": "allow"}}),
        (AskExpired(), {"outcome": "expired"}),
        (AskWithdrawn(cause="stopped"), {"outcome": "withdrawn", "cause": "stopped"}),
    ],
)
def test_an_asks_end_is_its_answer_frame_returned_once_taken(outcome: AskOutcome, told: dict[str, Any]) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        answering = asyncio.create_task(kind.answer(rt, "ask-1", outcome))
        frame = await read(relay)
        assert frame == {"type": "answer", "id": frame["id"], "ask_id": "ask-1", **told}
        await let_run(20)
        assert not answering.done()
        send(relay, TakenFrame(id=frame["id"]))
        await answering

    run(scenario)


@pytest.mark.parametrize("member", ["interrupt", "answer"])
def test_a_stop_or_an_answer_returns_at_the_engines_end(member: str) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = await turn(kind, rt, relay)
        if member == "interrupt":
            waiting = asyncio.create_task(kind.interrupt(rt))
        else:
            waiting = asyncio.create_task(kind.answer(rt, "ask-1", AskExpired()))
        assert (await read(relay))["type"] == member
        relay.exit(1)
        (await next_relay(rt)).exit(REFUSED)
        await waiting
        assert [event async for event in events] == [usage(None)]

    run(scenario)


# --- The ends of the relays inside a turn ---------------------------------------------------


@pytest.mark.parametrize("figures", [True, False])
def test_the_engines_end_is_reported_and_then_ends_the_turn_with_its_usage(figures: bool) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = await turn(kind, rt, relay)
        if figures:
            send(relay, FiguresFrame(seq=1, turn=3, input_tokens=2, output_tokens=2, cost_usd=None))
        send(relay, final(2, "Half"))
        assert await anext(events) == final_event("Half", "life/2")
        ending = asyncio.ensure_future(anext(events))
        relay.exit(1)
        (await next_relay(rt)).exit(REFUSED)
        assert await ending == (usage("life/1", 2) if figures else usage(None))
        assert rt.gone == [ENGINE_ENDED]
        with pytest.raises(StopAsyncIteration):
            await anext(events)
        assert rt.failures == []

    run(scenario)


def test_what_is_no_frame_ends_the_turn_with_its_error_and_fails_no_session() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = await turn(kind, rt, relay)
        relay.send(b"no frame\n")
        [failure, end] = [event async for event in events]
        assert isinstance(failure, ErrorEvent)
        assert (failure.data.code, failure.frame_id) == ("engine_protocol", None)
        assert "no frame" in failure.data.message
        assert end == usage(None)
        assert rt.failures == []
        assert relay.killed

    run(scenario)


def test_a_killed_relay_is_the_turns_error_and_the_next_relay_carries_the_turn_on() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = await turn(kind, rt, relay)
        send(relay, final(1, "Half"))
        assert await anext(events) == final_event("Half", "life/1")
        killed = asyncio.ensure_future(anext(events))
        assert await acks(relay, 1) == [1]
        relay.exit(137, output_truncated=True)
        assert await killed == error("relay_killed", RELAY_KILLED)
        relay = await next_relay(rt)
        assert (await read(relay))["acknowledged"] == "life/1"
        send(relay, HELLO)
        assert (await read(relay))["type"] == "turn"
        send(relay, final(2, "Done"), TurnDoneFrame(seq=3, turn=3))
        assert [event async for event in events] == [final_event("Done", "life/2"), usage("life/3")]
        assert rt.failures == []

    run(scenario)


def test_a_turn_whose_relays_end_unreported_inside_a_shutdown_raises() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = await turn(kind, rt, relay)
        ending = asyncio.ensure_future(anext(events))
        shutting_down = asyncio.create_task(kind.shutdown(rt))
        assert (await read(relay))["type"] == "shutdown"
        relay.exit(137, output_truncated=True)
        with pytest.raises(DeliveryEndedError, match=f"^{re.escape(RELAY_KILLED)}$"):
            await ending
        await shutting_down
        assert (rt.failures, rt.gone) == ([], [])

    run(scenario)


def test_a_turn_whose_hold_lost_its_compute_raises() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = await turn(kind, rt, relay)
        rt.compute = None
        relay.exit(0)
        with pytest.raises(DeliveryEndedError, match=r"^session session-1 has no compute up$"):
            await anext(events)
        assert rt.failures == []
        assert rt.gone == []

    run(scenario)
