"""The engine that outlived its relays or its holder: joined again, a turn it runs that the log does not hold ended."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.agent_kinds import (
    Acknowledged,
    AcknowledgedTurn,
    AskExpired,
    BridgeCallResult,
    ErrorEvent,
    KindEvent,
    ResolvedInput,
    RewindResult,
)
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection
from tai42_contract.sandbox import SandboxError

from tai42_agents.claude_code import ClaudeCodeKind
from tai42_agents.claude_code.engine.protocol import (
    CallFrame,
    EngineTurnFrame,
    RewindResultFrame,
    TakenFrame,
    TurnDoneFrame,
)
from tai42_agents.claude_code.kind.delivery import ENGINE_ENDED, DeliveryEndedError

from ._kind_engine import HELLO, REFUSED, final, final_event, next_relay, read, send, started, usage
from ._session_runtime_fake import FakeExecHandle, FakeSessionRuntime, FakeTurnRuntime, FakeWorkRuntime, HeldBridge
from ._waits import DEADLINE_SECONDS, let_run, until

pytestmark = pytest.mark.usefixtures("claude_deployment")

SIGNED_IN = {
    "claude_code": ResolvedConnection(
        id="c-1",
        connector_id="claude_code",
        shared=False,
        way="api_key",
        enabled_sub_services=[],
        credential=ConnectionCredential(access_token=None, fields={"anthropic_api_key": SecretStr("s")}),
    )
}
RUNS_TURN_1 = replace(HELLO, state="mid_turn", turn=1)


def run(scenario: Callable[[ClaudeCodeKind, FakeSessionRuntime], Coroutine[Any, Any, None]]) -> None:
    async def main() -> None:
        await scenario(ClaudeCodeKind(), FakeSessionRuntime(credentials=SIGNED_IN))

    asyncio.run(asyncio.wait_for(main(), DEADLINE_SECONDS))


async def turn(kind: ClaudeCodeKind, rt: FakeSessionRuntime, number: int) -> list[KindEvent]:
    return [event async for event in kind.turn(rt, ResolvedInput(turn=number, text="Go"))]


async def read_frame(relay: FakeExecHandle, kind: str) -> dict[str, Any]:
    frame = await read(relay)
    assert frame["type"] == kind
    return frame


async def take(relay: FakeExecHandle, kind: str) -> dict[str, Any]:
    """The next down frame, of the type ``kind``, taken by the engine."""
    frame = await read_frame(relay, kind)
    send(relay, TakenFrame(id=frame["id"]))
    return frame


async def lose_relays_in_turn_1(kind: ClaudeCodeKind, rt: FakeSessionRuntime, *calls: CallFrame) -> None:
    """Turn 1 ended by a relay's end while the sandbox starts no other, the sandbox well again after it.

    ``calls`` were made in the turn, and reached the bridge.
    """
    relay = await started(kind, rt)
    running = asyncio.create_task(turn(kind, rt, 1))
    await take(relay, "turn")
    send(relay, *calls)
    await until(lambda: len(rt.bridge.calls) == len(calls))
    rt.sandbox.start_error = SandboxError("no answer")
    relay.exit(1)
    [failure, end] = await running
    assert isinstance(failure, ErrorEvent)
    assert (failure.data.code, failure.data.fails_turn, end) == ("engine_protocol", True, usage(None))
    rt.sandbox.start_error = None
    assert (rt.failures, rt.gone) == ([], [])


async def start_next_engine_told_nothing(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
    """The engine after the one that ended is started, and reads its ``attach`` alone."""
    starting = asyncio.create_task(kind.start(rt))
    later = await next_relay(rt)
    send(later, replace(HELLO, engine_id="next"))
    await starting
    await read_frame(later, "attach")
    await let_run(20)
    assert later.written.empty()


def test_the_next_turn_runs_on_the_engine_joined_again_once_the_turn_it_ran_is_stopped() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)

        placing = asyncio.create_task(kind.place_credentials(rt))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, RUNS_TURN_1)
        assert (await take(relay, "interrupt"))["turn"] == 1
        assert relay.written.empty()
        send(relay, final(1, 1, "Late"), TurnDoneFrame(seq=2, turn=1))
        assert [(await read_frame(relay, "ack"))["seq"] for _ in range(2)] == [1, 2]
        await take(relay, "credentials")
        await placing

        running = asyncio.create_task(turn(kind, rt, 2))
        assert (await take(relay, "turn"))["turn"] == 2
        send(relay, final(3, 2), TurnDoneFrame(seq=4, turn=2))
        assert await running == [final_event("Done", "life/3"), usage("life/4")]
        assert (rt.failures, rt.gone) == ([], [])

    run(scenario)


def test_a_call_of_the_turn_the_relays_ended_is_answered_ended_and_the_turn_is_stopped_before_the_call_ends() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        bridge = rt._bridge = HeldBridge()
        await lose_relays_in_turn_1(
            kind, rt, CallFrame(seq=1, turn=1, call_id="c1", name="relay_send", arguments={"a": 1})
        )

        placing = asyncio.create_task(kind.place_credentials(rt))
        relay = await next_relay(rt)
        assert (await read_frame(relay, "attach"))["held"] == ["life/1"]
        send(relay, replace(RUNS_TURN_1, unanswered=["life/1"]))
        ended = {"type": "call_result", "call_id": "c1", "ok": False, "error": "turn 1 ended"}
        assert await read(relay) == ended
        assert (await take(relay, "interrupt"))["turn"] == 1
        send(relay, TurnDoneFrame(seq=2, turn=1))
        await read_frame(relay, "ack")
        await take(relay, "credentials")
        await placing

        bridge.release.set()
        await let_run(20)
        assert relay.written.empty()

    run(scenario)


@pytest.mark.parametrize("cut", [False, True], ids=["the act raises", "an act beside it fails"])
def test_a_join_after_an_acts_failure_tells_the_engine_what_the_log_holds_and_writes_no_frame_twice(cut: bool) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        running = asyncio.create_task(turn(kind, rt, 1))
        await take(relay, "turn")
        work = rt.works["w"] = FakeWorkRuntime("w")
        write, written = work.emit, asyncio.Event()

        async def emit_and_fail(event: KindEvent) -> None:
            await write(event)
            rt.logged = Acknowledged(frame_id=event.frame_id, turn=None)
            written.set()
            if cut:
                await asyncio.Event().wait()
            raise OSError("the reread after the write failed")

        async def call_fails(*arguments: Any) -> BridgeCallResult:
            await written.wait()
            raise OSError("the call broke")

        work.emit = emit_and_fail  # type: ignore[method-assign]
        event = replace(final(2, 1, "Written"), work_id="w")
        if cut:
            rt.bridge.call = call_fails  # type: ignore[method-assign]
            send(relay, CallFrame(seq=1, turn=1, call_id="c1", name="relay_send", arguments={}))
        send(relay, event)
        await running
        work.emit = write  # type: ignore[method-assign]

        placing = asyncio.create_task(kind.place_credentials(rt))
        relay = await next_relay(rt)
        assert (await read_frame(relay, "attach"))["acknowledged"] == "life/2"
        send(relay, HELLO, event, replace(final(3, 1, "Next"), work_id="w"))
        await take(relay, "credentials")
        assert [(await read_frame(relay, "ack"))["seq"] for _ in range(2)] == [2, 3]
        await placing
        assert [event.frame_id for event in work.events] == ["life/2", "life/3"]
        assert rt.failures == []

    run(scenario)


def test_an_engine_turn_whose_number_the_engine_had_not_read_is_refused_at_the_join_and_not_run() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        relay = await started(kind, rt)
        send(relay, EngineTurnFrame(seq=1, kind="timer"))
        assert await read(relay) == {"type": "turn_opened", "seq": 1, "turn": 1}
        rt.sandbox.start_error = SandboxError("no answer")
        relay.exit(1)
        await until(lambda: rt.turns[0].ended)
        rt.sandbox.start_error = None

        placing = asyncio.create_task(kind.place_credentials(rt))
        relay = await next_relay(rt)
        assert (await read_frame(relay, "attach"))["held"] == ["life/1"]
        send(relay, replace(HELLO, unanswered=["life/1"]))
        assert await read(relay) == {"type": "turn_opened", "seq": 1, "error": "turn 1 ended"}
        await take(relay, "credentials")
        await placing
        assert (rt.failures, rt.gone) == ([], [])

    run(scenario)


async def lose_relays_in_an_engine_turn_with_slow_writes(
    kind: ClaudeCodeKind, rt: FakeSessionRuntime, *calls: CallFrame
) -> FakeTurnRuntime:
    """The engine's turn 1 being ended as its relays end, each write of its end slower than a join; its runtime.

    ``calls`` were made in the turn, and reached its bridge, which holds them.
    """
    relay = await started(kind, rt)
    send(relay, EngineTurnFrame(seq=1, kind="timer"))
    assert await read(relay) == {"type": "turn_opened", "seq": 1, "turn": 1}
    [ending] = rt.turns
    ending._bridge = HeldBridge()
    send(relay, *calls)
    await until(lambda: len(ending.bridge.calls) == len(calls))
    emit, writing = ending.emit, asyncio.Event()

    async def slow_emit(event: KindEvent) -> None:
        writing.set()
        await let_run(1000)
        await emit(event)

    ending.emit = slow_emit  # type: ignore[method-assign]
    rt.sandbox.start_error = SandboxError("no answer")
    relay.exit(1)
    await writing.wait()
    rt.sandbox.start_error = None
    return ending


def test_a_join_before_an_engine_turns_end_is_written_reads_its_refusal_and_never_its_number() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        ending = await lose_relays_in_an_engine_turn_with_slow_writes(kind, rt)
        answering = asyncio.create_task(kind.answer(rt, "ask-1", AskExpired()))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, replace(HELLO, unanswered=["life/1"]))
        assert await read(relay) == {"type": "turn_opened", "seq": 1, "error": "turn 1 ended"}
        await take(relay, "answer")
        await answering
        assert not ending.ended
        await until(lambda: ending.ended)
        assert relay.written.empty()

    run(scenario)


def test_a_join_before_an_engine_turns_end_is_written_stops_it_with_its_calls_answered() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        call = CallFrame(seq=2, turn=1, call_id="c1", name="relay_send", arguments={})
        ending = await lose_relays_in_an_engine_turn_with_slow_writes(kind, rt, call)
        answering = asyncio.create_task(kind.answer(rt, "ask-1", AskExpired()))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, replace(RUNS_TURN_1, unanswered=["life/2"]))
        assert await read(relay) == {"type": "call_result", "call_id": "c1", "ok": False, "error": "turn 1 ended"}
        assert (await take(relay, "interrupt"))["turn"] == 1
        assert not ending.ended
        send(relay, TurnDoneFrame(seq=3, turn=1))
        await read_frame(relay, "ack")
        await take(relay, "answer")
        await answering

    run(scenario)


def test_an_engine_that_runs_no_turn_is_given_the_credentials_at_once() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        placing = asyncio.create_task(kind.place_credentials(rt))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, HELLO)
        await take(relay, "credentials")
        await placing
        assert rt.sandbox.started.empty()

    run(scenario)


def test_an_engine_that_ended_meanwhile_is_reported_gone_and_no_credentials_are_written() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        placing = asyncio.create_task(kind.place_credentials(rt))
        (await next_relay(rt)).exit(REFUSED)
        await placing
        assert (rt.failures, rt.gone) == ([], [ENGINE_ENDED])
        assert not any("creds" in " ".join(call.argv) for call in rt.sandbox.execs)

    run(scenario)


def test_an_engine_that_cannot_be_joined_again_fails_the_session() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        rt.sandbox.start_error = SandboxError("no answer")
        await kind.place_credentials(rt)
        [(code, message)] = rt.failures
        assert (code, rt.gone) == ("engine_protocol", [])
        assert "no answer" in message

    run(scenario)


def test_relays_that_end_while_the_turn_is_stopped_end_the_wait_and_fail_the_session() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        placing = asyncio.create_task(kind.place_credentials(rt))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, RUNS_TURN_1)
        await take(relay, "interrupt")
        relay.send(b"no frame\n")
        await placing
        [(code, _)] = rt.failures
        assert code == "engine_protocol"

    run(scenario)


def test_the_holds_end_while_the_turn_is_stopped_is_raised() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        placing = asyncio.create_task(kind.place_credentials(rt))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, RUNS_TURN_1)
        await take(relay, "interrupt")
        rt.end_hold()
        with pytest.raises(DeliveryEndedError):
            await placing
        assert (rt.failures, rt.gone) == ([], [])

    run(scenario)


def test_a_rewind_is_asked_of_the_engine_joined_again() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        rewinding = asyncio.create_task(kind.rewind(rt, 1))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, HELLO)
        frame = await read_frame(relay, "rewind")
        send(relay, RewindResultFrame(id=frame["id"], files_restored=False))
        assert await rewinding == RewindResult(files_restored=False)

    run(scenario)


def test_an_asks_end_after_the_relays_failure_joins_the_engine_again_and_is_handed_to_it() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        answering = asyncio.create_task(kind.answer(rt, "ask-1", AskExpired()))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, HELLO)
        assert (await take(relay, "answer"))["ask_id"] == "ask-1"
        await answering
        assert (rt.failures, rt.gone) == ([], [])

    run(scenario)


def test_an_asks_end_whose_engine_is_found_gone_is_reported_and_goes_to_no_engine() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        answering = asyncio.create_task(kind.answer(rt, "ask-1", AskExpired()))
        (await next_relay(rt)).exit(REFUSED)
        await answering
        assert (rt.failures, rt.gone) == ([], [ENGINE_ENDED])

        await start_next_engine_told_nothing(kind, rt)

    run(scenario)


def test_a_join_that_finds_the_engine_gone_leaves_it_up_no_more() -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        await lose_relays_in_turn_1(kind, rt)
        placing = asyncio.create_task(kind.place_credentials(rt))
        (await next_relay(rt)).exit(REFUSED)
        await placing
        await kind.answer(rt, "ask-1", AskExpired())
        assert rt.sandbox.started.empty()
        assert (rt.failures, rt.gone) == ([], [ENGINE_ENDED])
        await start_next_engine_told_nothing(kind, rt)

    run(scenario)


@pytest.mark.parametrize("held", [None, AcknowledgedTurn(turn=4, frame_id=None)])
def test_an_attach_stops_the_turn_the_engine_runs_that_the_log_does_not_hold_open(
    held: AcknowledgedTurn | None,
) -> None:
    async def scenario(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> None:
        attaching = asyncio.create_task(kind.attach(rt, Acknowledged(frame_id=None, turn=held, asks=[])))
        relay = await next_relay(rt)
        await read_frame(relay, "attach")
        send(relay, RUNS_TURN_1)
        assert (await take(relay, "interrupt"))["turn"] == 1
        await let_run(20)
        assert not attaching.done()
        send(relay, TurnDoneFrame(seq=1, turn=1))
        assert await attaching == "idle"
        assert (rt.failures, rt.gone) == ([], [])

    run(scenario)
