"""The input's turn on the holder's side: its frame, its events and usage, its stop, an ask's end, and each end."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Sequence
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
    ErrorEvent,
    KindEvent,
    KindFailure,
    ResolvedAttachment,
    ResolvedInput,
    UnseenLine,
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

from ._kind_engine import HELLO, REFUSED, TOOL, final, final_event, next_relay, read, send, started, usage
from ._session_runtime_fake import FakeExecHandle, FakeSessionRuntime, FakeToolBridge, FakeWorkRuntime, HeldBridge
from ._waits import DEADLINE_SECONDS, let_run, until

pytestmark = pytest.mark.usefixtures("claude_deployment")


def run(scenario: Callable[[ClaudeCodeKind, FakeSessionRuntime], Coroutine[Any, Any, None]]) -> None:
    async def main() -> None:
        await scenario(ClaudeCodeKind(), FakeSessionRuntime(tools=[TOOL]))

    asyncio.run(asyncio.wait_for(main(), DEADLINE_SECONDS))


def error(code: str, message: str) -> ErrorEvent:
    return ErrorEvent(data=KindFailure(code=code, message=message, fails_turn=False))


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
        line_files = [
            ResolvedAttachment(path=".inbox/3/b.png", media_type="image/png", kind=MediaKind.IMAGE),
            ResolvedAttachment(path=".inbox/3/c.txt", media_type="text/plain", kind=MediaKind.DOCUMENT),
        ]
        unseen = [
            UnseenLine(role="user", content="Is it up?", attachments=line_files),
            UnseenLine(role="assistant", content="It is."),
        ]
        events = aiter(kind.turn(rt, ResolvedInput(turn=3, text="Look", attachments=[image], unseen=unseen)))
        first = asyncio.ensure_future(anext(events))
        frame = await read(relay)
        assert frame == {
            "type": "turn",
            "id": frame["id"],
            "turn": 3,
            "input": {
                "text": "Look",
                "attachments": [{"path": ".inbox/3/a.png", "media_type": "image/png", "kind": "image"}],
                "unseen": [
                    {
                        "role": "user",
                        "content": "Is it up?",
                        "attachments": [
                            {"path": ".inbox/3/b.png", "media_type": "image/png", "kind": "image"},
                            {"path": ".inbox/3/c.txt", "media_type": "text/plain", "kind": "document"},
                        ],
                    },
                    {"role": "assistant", "content": "It is.", "attachments": []},
                ],
            },
            "reach": [{"name": "relay_send", "description": "Send an event"}],
        }
        send(
            relay,
            final(1, 3, "Seen"),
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


def test_a_turn_s_files_carry_their_conversion_s_result_or_its_error() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        text = ResolvedAttachment(path=".inbox/3/a.txt", media_type="text/plain", kind=MediaKind.DOCUMENT)
        converted = ResolvedAttachment(
            path=".inbox/3/a.pdf", media_type="application/pdf", kind=MediaKind.DOCUMENT, converted=text
        )
        refused = ResolvedAttachment(
            path=".inbox/3/b.pdf",
            media_type="application/pdf",
            kind=MediaKind.DOCUMENT,
            conversion_error="The document is locked.",
        )
        unseen = [UnseenLine(role="user", content="And this", attachments=[refused])]
        events = aiter(kind.turn(rt, ResolvedInput(turn=3, text="Look", attachments=[converted], unseen=unseen)))
        first = asyncio.ensure_future(anext(events))
        sent = (await read(relay))["input"]
        assert sent["attachments"] == [
            {
                "path": ".inbox/3/a.pdf",
                "media_type": "application/pdf",
                "kind": "document",
                "converted": {"path": ".inbox/3/a.txt", "media_type": "text/plain", "kind": "document"},
            }
        ]
        assert sent["unseen"][0]["attachments"] == [
            {
                "path": ".inbox/3/b.pdf",
                "media_type": "application/pdf",
                "kind": "document",
                "conversion_error": "The document is locked.",
            }
        ]
        send(relay, final(1, 3, "Seen"), TurnDoneFrame(seq=2, turn=3))
        assert await first == final_event("Seen", "life/1")
        assert [event async for event in events] == [usage("life/2")]

    run(scenario)


ON_TURN_4 = Acknowledged(frame_id="life/9", turn=AcknowledgedTurn(turn=4, frame_id=None), asks=[])


def test_the_turn_an_attach_found_running_is_gone_on_with_and_a_turn_after_it_is_sent() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        attaching = asyncio.create_task(kind.attach(rt, ON_TURN_4))
        relay = await next_relay(rt)
        hello = replace(HELLO, state="mid_turn", turn=4)
        # Its frames come before the platform asks for the turn.
        send(relay, hello, final(10, 4, "Done"), TurnDoneFrame(seq=11, turn=4))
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


def test_a_turn_the_platform_closes_early_is_stopped_and_waited_out_and_the_next_one_runs() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = kind.turn(rt, ResolvedInput(turn=3, text="Go"))
        assert isinstance(events, AsyncGenerator)
        first = asyncio.ensure_future(anext(events))
        assert (await read(relay))["type"] == "turn"
        send(relay, final(1, 3, "Half"))
        assert await first == final_event("Half", "life/1")
        closing = asyncio.create_task(events.aclose())
        stop = await read(relay)
        assert (stop["type"], stop["turn"]) == ("interrupt", 3)
        assert await acks(relay, 1) == [1]
        send(relay, TakenFrame(id=stop["id"]), final(2, 3, "Late"))
        assert await acks(relay, 1) == [2]
        await let_run(20)
        assert not closing.done()
        send(relay, TurnDoneFrame(seq=3, turn=3))
        await closing
        assert await acks(relay, 1) == [3]
        next_turn = aiter(kind.turn(rt, ResolvedInput(turn=4, text="Next")))
        waiting = asyncio.ensure_future(anext(next_turn))
        assert (await read(relay))["turn"] == 4
        send(relay, final(4, 4, "Done"))
        assert await waiting == final_event("Done", "life/4")

    run(scenario)


def test_a_turn_the_platform_closes_early_answers_its_calls_ended_and_is_stopped_without_waiting() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        bridge = rt._bridge = HeldBridge()
        events = kind.turn(rt, ResolvedInput(turn=3, text="Go"))
        assert isinstance(events, AsyncGenerator)
        first = asyncio.ensure_future(anext(events))
        assert (await read(relay))["type"] == "turn"
        send(relay, CallFrame(seq=1, turn=3, call_id="c1", name="relay_send", arguments={}), final(2, 3, "Half"))
        assert await first == final_event("Half", "life/2")
        closing = asyncio.create_task(events.aclose())
        # The event's ``ack`` is written beside them.
        told = [frame for frame in [await read(relay) for _ in range(3)] if frame["type"] != "ack"]
        ended = {"type": "call_result", "call_id": "c1", "ok": False, "error": "turn 3 ended"}
        assert told == [ended, {"type": "interrupt", "id": told[1]["id"], "turn": 3}]
        send(relay, TakenFrame(id=told[1]["id"]), TurnDoneFrame(seq=3, turn=3))
        await closing
        assert await acks(relay, 1) == [3]
        bridge.release.set()
        await let_run(20)
        assert relay.written.empty()

    run(scenario)


@pytest.mark.parametrize("end", ["engine_gone", "engine_protocol"])
def test_a_turn_closed_early_is_waited_for_no_longer_than_its_relays(end: str) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = kind.turn(rt, ResolvedInput(turn=3, text="Go"))
        assert isinstance(events, AsyncGenerator)
        first = asyncio.ensure_future(anext(events))
        assert (await read(relay))["type"] == "turn"
        send(relay, final(1, 3, "Half"))
        await first
        closing = asyncio.create_task(events.aclose())
        assert (await read(relay))["type"] == "interrupt"
        assert await acks(relay, 1) == [1]
        if end == "engine_gone":
            relay.exit(1)
            (await next_relay(rt)).exit(REFUSED)
        else:
            relay.send(b"no frame\n")
        await closing
        assert rt.gone == ([ENGINE_ENDED] if end == "engine_gone" else [])
        assert rt.failures == []

    run(scenario)


def test_an_event_handed_when_the_hold_ends_is_not_acknowledged() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = aiter(kind.turn(rt, ResolvedInput(turn=3, text="Go")))
        first = asyncio.ensure_future(anext(events))
        assert (await read(relay))["type"] == "turn"
        send(relay, final(1, 3, "one"), final(2, 3, "two"))
        assert await first == final_event("one", "life/1")
        assert await anext(events) == final_event("two", "life/2")
        assert await acks(relay, 1) == [1]
        # The platform ends the hold, then cancels the turn's task, which closes its iterator.
        rt.end_hold()
        assert isinstance(events, AsyncGenerator)
        await events.aclose()
        await until(lambda: relay.killed)
        await let_run(10)
        assert relay.written.empty()
        assert (rt.failures, rt.gone) == ([], [])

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


class SlowListing(FakeToolBridge):
    """A bridge whose listing returns, or raises ``failure``, once ``release`` is set."""

    def __init__(self, failure: Exception | None = None) -> None:
        super().__init__([TOOL])
        self.failure = failure
        self.listing = asyncio.Event()
        self.release = asyncio.Event()

    async def list(self) -> Sequence[BridgeTool]:
        self.listing.set()
        await self.release.wait()
        if self.failure is not None:
            raise self.failure
        return await super().list()


async def building(kind: ClaudeCodeKind, rt: FakeSessionRuntime, bridge: SlowListing) -> AsyncIterator[KindEvent]:
    """Turn 3 begun, its frame being built."""
    rt._bridge = bridge
    events = aiter(kind.turn(rt, ResolvedInput(turn=3, text="Go")))
    first = asyncio.ensure_future(anext(events))
    await bridge.listing.wait()
    return _first_then(first, events)


@pytest.mark.parametrize("end", ["engine_gone", "protocol_fault"])
def test_a_turn_the_reported_end_ended_while_its_frame_was_built_gives_that_end_and_is_sent_never(end: str) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        bridge = SlowListing()
        events = await building(kind, rt, bridge)
        if end == "engine_gone":
            relay.exit(1)
            (await next_relay(rt)).exit(REFUSED)
            await until(lambda: rt.gone)
        else:
            relay.send(b"no frame\n")
            await until(lambda: relay.killed)
            await let_run(20)
        bridge.release.set()
        given = [event async for event in events]
        assert given[-1] == usage(None)
        assert [event.data.code for event in given[:-1] if isinstance(event, ErrorEvent)] == (
            [] if end == "engine_gone" else ["engine_protocol"]
        )
        assert relay.written.empty()
        # Nothing was kept for it: the next engine is sent nothing.
        later = await started(kind, rt)
        await let_run(20)
        assert later.written.empty()

    run(scenario)


def test_a_turn_whose_relays_end_unreported_while_its_frame_is_built_raises_and_is_sent_never() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        bridge = SlowListing()
        events = await building(kind, rt, bridge)
        shutting_down = asyncio.create_task(kind.shutdown(rt))
        assert (await read(relay))["type"] == "shutdown"
        relay.exit(137, output_truncated=True)
        await shutting_down
        bridge.release.set()
        with pytest.raises(DeliveryEndedError, match=f"^{re.escape(RELAY_KILLED)}$"):
            await anext(events)
        assert relay.written.empty()
        # The shutdown is kept for the next engine, and the turn is not.
        later = await started(kind, rt)
        assert (await read(later))["type"] == "shutdown"
        await let_run(20)
        assert later.written.empty()

    run(scenario)


def test_a_stop_while_the_turns_frame_is_built_is_sent_after_the_frame() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        bridge = SlowListing()
        await building(kind, rt, bridge)
        stopping = asyncio.create_task(kind.interrupt(rt))
        await let_run(20)
        assert relay.written.empty()
        bridge.release.set()
        frame, stop = await read(relay), await read(relay)
        assert [(frame["type"], frame["turn"]), (stop["type"], stop["turn"])] == [("turn", 3), ("interrupt", 3)]
        send(relay, TakenFrame(id=stop["id"]))
        await stopping

    run(scenario)


def test_a_stop_of_a_turn_whose_frame_build_raises_sends_nothing() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        bridge = SlowListing(RuntimeError("listing failed"))
        events = await building(kind, rt, bridge)
        stopping = asyncio.create_task(kind.interrupt(rt))
        await let_run(20)
        bridge.release.set()
        with pytest.raises(RuntimeError, match=r"^listing failed$"):
            await anext(events)
        await stopping
        await let_run(20)
        assert relay.written.empty()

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
        send(relay, final(1, 7, "Late"), TurnDoneFrame(seq=2, turn=7))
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
        send(relay, final(2, 3, "Half"))
        assert await anext(events) == final_event("Half", "life/2")
        ending = asyncio.ensure_future(anext(events))
        relay.exit(1)
        (await next_relay(rt)).exit(REFUSED)
        assert await ending == usage(None, 2 if figures else None)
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
        assert (failure.data.code, failure.data.fails_turn, failure.frame_id) == ("engine_protocol", True, None)
        assert "no frame" in failure.data.message
        assert end == usage(None)
        assert rt.failures == []
        assert relay.killed

    run(scenario)


def test_a_killed_relay_is_the_turns_error_and_the_next_relay_carries_the_turn_on() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        events = await turn(kind, rt, relay)
        send(relay, final(1, 3, "Half"))
        assert await anext(events) == final_event("Half", "life/1")
        killed = asyncio.ensure_future(anext(events))
        assert await acks(relay, 1) == [1]
        relay.exit(137, output_truncated=True)
        assert await killed == error("relay_killed", RELAY_KILLED)
        relay = await next_relay(rt)
        assert (await read(relay))["acknowledged"] == "life/1"
        send(relay, HELLO)
        assert (await read(relay))["type"] == "turn"
        send(relay, final(2, 3, "Done"), TurnDoneFrame(seq=3, turn=3))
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
