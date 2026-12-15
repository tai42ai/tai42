"""The holder's side of the delivery rule: what is kept, sent again, acted on once, and each way the relays end."""

from __future__ import annotations

import asyncio
import gc
import json
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.sandbox import SandboxError, SandboxExecTimeoutError

from tai42_agents.claude_code.engine.codec import ProtocolFault, frame_bytes, frame_id, write_up_frame
from tai42_agents.claude_code.engine.protocol import (
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    AttachFrame,
    CallFrame,
    CallResultFrame,
    CredentialsFrame,
    DescribeFrame,
    DescribeResultFrame,
    EngineEvent,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FatalFrame,
    FiguresFrame,
    HelloFrame,
    InterruptFrame,
    RelayEndFrame,
    RewindFrame,
    RewindResultFrame,
    SettingSignin,
    ShutdownFrame,
    ShutdownResultFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnOpenedFrame,
    UpFrame,
)
from tai42_agents.claude_code.kind.delivery import (
    ENGINE_ENDED,
    RELAY_KILLED,
    Deliveries,
    Delivery,
    DeliveryActs,
    DeliveryEndedError,
    EngineGoneError,
    HoldDroppedError,
    RelayFailedError,
    UnsendableFrameError,
)
from tai42_agents.claude_code.kind.relay import RelaySettings

from ._session_runtime_fake import FakeExecHandle, FakeSessionRuntime

SETTINGS = RelaySettings(frame_max_bytes=10_000, exec_output_bytes=50_000, exec_timeout_seconds=60)
ATTACH = AttachFrame(acknowledged="life/3", turn=None, asks=[], held=[])
HELLO = HelloFrame(engine_id="life", sdk_version="1", state="idle")
NO_FRAME_FITS = (
    "the relay ends before the engine's next frame; set TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES over "
    "TAI_AGENTS_CLAUDE_FRAME_MAX_BYTES: relay_end"
)


class Kind:
    """The acts of a kind that records each, and what each raises or answers."""

    def __init__(self) -> None:
        self.acted: list[Any] = []
        self.ids: list[str] = []
        self.ends: list[tuple[str, str]] = []
        self.kills: list[str] = []
        self.starts_the_next_relay = True
        self.act_error: Exception | None = None
        self.report_error: Exception | None = None
        self.kill_error: Exception | None = None
        self.hold = asyncio.Event()
        self.hold.set()

    async def act(self, runtime: SessionRuntime, frame: Any, frame_id: str) -> None:
        self.acted.append(frame)
        self.ids.append(frame_id)
        await self.hold.wait()
        if self.act_error is not None:
            raise self.act_error

    async def fail(self, runtime: SessionRuntime, frame: FailFrame) -> None:
        await runtime.fail(frame.code, frame.message)

    async def _ended(self, name: str, cause: object) -> None:
        self.ends.append((name, str(cause)))
        if self.report_error is not None:
            raise self.report_error

    async def engine_gone(self, runtime: SessionRuntime, message: str) -> None:
        await self._ended("engine_gone", message)

    async def protocol_fault(self, runtime: SessionRuntime, message: str) -> None:
        await self._ended("protocol_fault", message)

    async def act_failed(self, runtime: SessionRuntime, error: Exception) -> None:
        await self._ended("act_failed", error)

    async def relay_killed(self, runtime: SessionRuntime, message: str) -> bool:
        self.kills.append(message)
        if self.kill_error is not None:
            raise self.kill_error
        return self.starts_the_next_relay

    def acts(self) -> DeliveryActs:
        return DeliveryActs(
            act=self.act,
            fail=self.fail,
            engine_gone=self.engine_gone,
            protocol_fault=self.protocol_fault,
            relay_killed=self.relay_killed,
            act_failed=self.act_failed,
        )


class Hold:
    """One hold's delivery, and the engine the test plays on each relay."""

    def __init__(self) -> None:
        self.kind = Kind()
        self.runtime = FakeSessionRuntime()
        self.sandbox = self.runtime.sandbox
        self.delivery = Delivery(self.runtime, self.kind.acts())

    async def relay(self, *frames: UpFrame) -> FakeExecHandle:
        """The next relay the holder started, its ``attach`` read and ``frames`` sent on it."""
        handle = await asyncio.wait_for(self.sandbox.started.get(), 5)
        assert (await read(handle))["type"] == "attach"
        send(handle, *frames)
        return handle

    async def opened(self, *frames: UpFrame) -> FakeExecHandle:
        opening = asyncio.create_task(self.delivery.open(ATTACH, SETTINGS))
        handle = await self.relay(HELLO, *frames)
        assert await opening == HELLO
        return handle

    async def refuse(self) -> None:
        """The next relay's join is refused."""
        (await self.relay()).exit(3)

    async def wait_closed(self) -> None:
        """The relays ended for good and the end's report was made."""
        await asyncio.wait_for(self.delivery.wait_end(), 5)
        for _ in range(10):
            await asyncio.sleep(0)


def send(handle: FakeExecHandle, *frames: UpFrame) -> None:
    for frame in frames:
        handle.send(write_up_frame(frame, max_body_bytes=10_000, store=lambda path, data: None))


async def read(handle: FakeExecHandle) -> dict[str, Any]:
    """The next down frame the holder wrote, its version apart."""
    data = await asyncio.wait_for(handle.written.get(), 5)
    body = json.loads(data.split(b"\n", 1)[1])
    assert body.pop("v") == 2
    return body


def event(seq: int) -> EventFrame:
    return EventFrame(seq=seq, turn=1, event=EngineEvent(name="message.final", data={"text": str(seq)}))


def call(seq: int) -> CallFrame:
    return CallFrame(seq=seq, turn=1, call_id=f"c{seq}", name="relay_send", arguments={})


def asked(frame: Any, engine_id: str = "life") -> str:
    """The id an engine life's frame is acted on and answered by."""
    return frame_id(engine_id, frame.seq)


def ack(seq: int) -> dict[str, Any]:
    return {"type": "ack", "seq": seq}


def run(scenario: Callable[[Hold], Coroutine[Any, Any, None]]) -> None:
    async def main() -> None:
        hold = Hold()
        try:
            await scenario(hold)
        finally:
            await hold.delivery.close()

    asyncio.run(main())


async def cause_of(waiting: asyncio.Task[Any]) -> Exception:
    with pytest.raises(DeliveryEndedError) as raised:
        await asyncio.wait_for(waiting, 5)
    assert str(raised.value) == str(raised.value.cause)
    return raised.value.cause


# --- Up frames ------------------------------------------------------------------------------


def test_the_attach_is_the_relays_first_frame_and_the_hello_is_given() -> None:
    async def scenario(hold: Hold) -> None:
        assert not hold.delivery.is_open
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS))
        handle = await asyncio.wait_for(hold.sandbox.started.get(), 5)
        assert await read(handle) == {"type": "attach", "acknowledged": "life/3", "turn": None, "asks": [], "held": []}
        send(handle, HELLO)
        assert await opening == HELLO
        assert hold.delivery.is_open
        with pytest.raises(RuntimeError, match=r"^the session's relay is open$"):
            await hold.delivery.open(ATTACH, SETTINGS)

    run(scenario)


def test_an_event_is_acknowledged_once_its_act_returned_and_before_the_next_is_read() -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.hold.clear()
        handle = await hold.opened(event(1), TurnDoneFrame(seq=2, turn=1))
        while not hold.kind.acted:
            await asyncio.sleep(0)
        assert hold.kind.acted == [event(1)]
        assert handle.written.empty()
        hold.kind.hold.set()
        assert [await read(handle), await read(handle)] == [ack(1), ack(2)]
        assert hold.kind.acted == [event(1), TurnDoneFrame(seq=2, turn=1)]

    run(scenario)


def test_a_frame_presented_again_is_answered_again_and_acted_on_once() -> None:
    ask = AskFrame(seq=2, turn=1, question="Go on?", answer_format="text")
    opens = EngineTurnFrame(seq=3, kind=None)
    waiting = CallFrame(seq=4, turn=1, call_id="c", name="relay_send", arguments={})
    fail = FailFrame(seq=5, code="resume_failed", message="no")
    presented = [event(1), ask, opens, waiting, fail]

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(*presented)
        assert [await read(first), await read(first)] == [ack(1), ack(5)]
        await hold.delivery.answer(asked(ask), AskRaisedFrame(seq=2, ask_id="a"))
        await hold.delivery.answer(asked(opens), TurnOpenedFrame(seq=3, turn=7))
        first.exit(0)
        second = await hold.relay(HELLO, *presented)
        raised, opened = {"type": "ask_raised", "seq": 2, "ask_id": "a"}, {"type": "turn_opened", "seq": 3, "turn": 7}
        assert [await read(second) for _ in range(4)] == [ack(1), raised, opened, ack(5)]
        assert hold.kind.acted == [event(1), ask, opens, waiting]
        assert hold.runtime.failures == [("resume_failed", "no")]
        await hold.delivery.answer(asked(waiting), CallResultFrame(call_id="c", ok=True, result=1))
        assert await read(second) == {"type": "call_result", "call_id": "c", "ok": True, "result": 1}

    run(scenario)


def test_an_answered_call_or_describe_presented_again_is_acted_on_again() -> None:
    call = CallFrame(seq=1, turn=1, call_id="c", name="relay_send", arguments={})
    describe = DescribeFrame(seq=2, name="relay_send")

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(call, describe, event(3))
        assert await read(first) == ack(3)
        # The relay takes both answers and ends before the engine reads them.
        await hold.delivery.answer(asked(call), CallResultFrame(call_id="c", ok=False, error="no"))
        await hold.delivery.answer(asked(describe), DescribeResultFrame(name="relay_send", error="no"))
        first.exit(0)
        second = await hold.relay(HELLO, call, describe, event(4))
        assert await read(second) == ack(4)
        assert hold.kind.acted == [call, describe, event(3), call, describe, event(4)]

    run(scenario)


def test_figures_are_handed_each_time_and_acknowledged_by_nothing() -> None:
    figures = FiguresFrame(seq=1, turn=1, input_tokens=1, output_tokens=None, cost_usd=None)

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(figures, event(2))
        assert await read(first) == ack(2)
        first.exit(0)
        second = await hold.relay(HELLO, figures, event(3))
        assert await read(second) == ack(3)
        assert hold.kind.acted == [figures, event(2), figures, event(3)]

    run(scenario)


def test_an_answer_json_has_no_form_for_is_the_callers_to_replace() -> None:
    call = CallFrame(seq=1, turn=1, call_id="c", name="relay_send", arguments={})

    async def scenario(hold: Hold) -> None:
        handle = await hold.opened(call, event(2))
        assert await read(handle) == ack(2)
        with pytest.raises(UnsendableFrameError) as raised:
            await hold.delivery.answer(asked(call), CallResultFrame(call_id="c", ok=True, result=float("nan")))
        assert str(raised.value) == "Out of range float values are not JSON compliant: nan"
        with pytest.raises(UnsendableFrameError, match=r"^Object of type set is not JSON serializable$"):
            await hold.delivery.answer(asked(call), CallResultFrame(call_id="c", ok=True, result=set()))
        assert handle.written.empty()
        await hold.delivery.answer(asked(call), CallResultFrame(call_id="c", ok=False, error=str(raised.value)))
        assert (await read(handle))["error"] == str(raised.value)

    run(scenario)


def test_an_answer_to_an_engine_that_ended_goes_nowhere() -> None:
    old_call = CallFrame(seq=1, turn=1, call_id="old", name="relay_send", arguments={})
    old_ask = AskFrame(seq=2, turn=1, question="Old?", answer_format="text")
    new_call = CallFrame(seq=1, turn=2, call_id="new", name="relay_send", arguments={})
    new_ask = AskFrame(seq=2, turn=2, question="New?", answer_format="text")

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(old_call, old_ask)
        while len(hold.kind.acted) < 2:
            await asyncio.sleep(0)
        first.exit(0)
        await hold.refuse()
        await hold.wait_closed()
        await hold.delivery.answer(asked(old_call), CallResultFrame(call_id="old", ok=True, result=None))
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS))
        second = await hold.relay(HelloFrame(engine_id="next", sdk_version="1", state="idle"), new_call, new_ask)
        await opening
        while len(hold.kind.acted) < 4:
            await asyncio.sleep(0)
        assert hold.kind.ids == ["life/1", "life/2", "next/1", "next/2"]
        # The ended life's acts end after the next life asked under the same numbers.
        await hold.delivery.answer(asked(old_call), CallResultFrame(call_id="old", ok=True, result=None))
        await hold.delivery.answer(asked(old_ask), AskRaisedFrame(seq=2, ask_id="old-ask"))
        await hold.delivery.answer(asked(new_call, "next"), CallResultFrame(call_id="new", ok=True, result=None))
        await hold.delivery.answer(asked(new_ask, "next"), AskRaisedFrame(seq=2, ask_id="new-ask"))
        assert await read(second) == {"type": "call_result", "call_id": "new", "ok": True, "result": None}
        assert await read(second) == {"type": "ask_raised", "seq": 2, "ask_id": "new-ask"}

    run(scenario)


# --- Down frames ----------------------------------------------------------------------------


def test_a_request_returns_the_reply_that_names_it() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        stop = asyncio.create_task(hold.delivery.request(InterruptFrame(id="s", turn=1)))
        rewind = asyncio.create_task(hold.delivery.request(RewindFrame(id="r", turn=1)))
        assert await read(handle) == {"type": "interrupt", "id": "s", "turn": 1}
        assert await read(handle) == {"type": "rewind", "id": "r", "turn": 1}
        # A reply to a frame sent twice comes twice.
        done = RewindResultFrame(id="r", files_restored=True)
        send(handle, done, TakenFrame(id="s"), TakenFrame(id="s"))
        assert await rewind == done
        assert await stop == TakenFrame(id="s")

    run(scenario)


def test_every_frame_not_taken_is_sent_again_in_order_before_an_answer() -> None:
    async def scenario(hold: Hold) -> None:
        assert await hold.delivery.request(InterruptFrame(id="1", turn=1)) is None
        first = await hold.opened()
        await hold.delivery.post(InterruptFrame(id="2", turn=1))
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="3", turn=1)))
        assert [(await read(first))["id"] for _ in range(3)] == ["1", "2", "3"]
        send(first, TakenFrame(id="2"), event(1))
        assert await read(first) == ack(1)
        first.exit(0)
        second = await hold.relay(HELLO, event(1))
        assert [(await read(second))["id"] for _ in range(2)] == ["1", "3"]
        assert await read(second) == ack(1)
        send(second, TakenFrame(id="3"))
        assert await waiting == TakenFrame(id="3")

    run(scenario)


def test_a_frame_sent_between_two_relays_goes_on_the_next() -> None:
    async def scenario(hold: Hold) -> None:
        first = await hold.opened()
        first.exit(0)
        second = await hold.relay()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await asyncio.sleep(0)
        assert second.written.empty()
        send(second, HELLO)
        assert (await read(second))["id"] == "1"
        send(second, TakenFrame(id="1"))
        assert await waiting == TakenFrame(id="1")

    run(scenario)


@pytest.mark.parametrize("sent", ["before the relay ends", "between two relays", "before the frame is read again"])
@pytest.mark.parametrize(
    ("asking", "told", "naming"),
    [
        (
            AskFrame(seq=1, turn=1, question="Go on?", answer_format="text"),
            AskRaisedFrame(seq=1, ask_id="a"),
            AnswerFrame(id="1", ask_id="a", outcome="answered", answer="yes"),
        ),
        (EngineTurnFrame(seq=1, kind=None), TurnOpenedFrame(seq=1, turn=7), InterruptFrame(id="1", turn=7)),
    ],
)
def test_the_engine_is_told_again_of_what_a_kept_frame_names_before_the_frame(
    asking: AskFrame | EngineTurnFrame,
    told: AskRaisedFrame | TurnOpenedFrame,
    naming: AnswerFrame | InterruptFrame,
    sent: str,
) -> None:
    telling = "ask_raised" if isinstance(told, AskRaisedFrame) else "turn_opened"

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(asking)
        while not hold.kind.acted:
            await asyncio.sleep(0)
        # Lost with the first relay: the engine presents its frame again.
        await hold.delivery.answer(asked(asking), told)
        if sent == "before the relay ends":
            await hold.delivery.post(naming)
        first.exit(0)
        second = await hold.relay()
        if sent == "between two relays":
            await hold.delivery.post(naming)
        send(second, HELLO)
        if sent == "before the frame is read again":
            while not hold.sandbox.started.empty() or hold.delivery._relay is None:
                await asyncio.sleep(0)
            await hold.delivery.post(naming)
        send(second, asking)
        assert [(await read(second))["type"] for _ in range(3)] == [telling, naming.type, telling]
        assert hold.kind.acted == [asking]

    run(scenario)


def test_an_answer_given_while_a_kept_frame_is_written_loses_neither(monkeypatch: pytest.MonkeyPatch) -> None:
    opens = EngineTurnFrame(seq=1, kind=None)
    call = CallFrame(seq=2, turn=7, call_id="c", name="relay_send", arguments={})

    async def scenario(hold: Hold) -> None:
        handle = await hold.opened(opens, call)
        while len(hold.kind.acted) < 2:
            await asyncio.sleep(0)
        await hold.delivery.answer(asked(opens), TurnOpenedFrame(seq=1, turn=7))
        assert (await read(handle))["type"] == "turn_opened"
        written, takes = handle.write_stdin, asyncio.Event()

        async def write_slowly(data: bytes) -> None:
            await written(data)
            await takes.wait()

        monkeypatch.setattr(handle, "write_stdin", write_slowly)
        posting = asyncio.create_task(hold.delivery.post(InterruptFrame(id="1", turn=7)))
        assert (await read(handle))["type"] == "turn_opened"
        answering = asyncio.create_task(
            hold.delivery.answer(asked(call), CallResultFrame(call_id="c", ok=True, result=1))
        )
        await asyncio.sleep(0)
        takes.set()
        await asyncio.gather(posting, answering)
        assert [(await read(handle))["type"] for _ in range(2)] == ["interrupt", "call_result"]

    run(scenario)


def test_an_engine_is_told_again_of_nothing_a_frame_does_not_name_nor_of_what_another_asked() -> None:
    ask = AskFrame(seq=1, turn=1, question="Go on?", answer_format="text")

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(ask)
        while not hold.kind.acted:
            await asyncio.sleep(0)
        await hold.delivery.answer(asked(ask), AskRaisedFrame(seq=1, ask_id="a"))
        await hold.delivery.post(AnswerFrame(id="1", ask_id="b", outcome="expired"))
        await hold.delivery.post(ShutdownFrame(id="2"))
        assert [(await read(first))["type"] for _ in range(3)] == ["ask_raised", "answer", "shutdown"]
        first.exit(0)
        second = await hold.relay(HelloFrame(engine_id="other", sdk_version="1", state="idle"), event(1))
        assert await read(second) == ack(1)

    run(scenario)


def test_a_down_frame_json_has_no_form_for_is_not_kept() -> None:
    async def scenario(hold: Hold) -> None:
        with pytest.raises(UnsendableFrameError):
            await hold.delivery.post(InterruptFrame(id="1", turn=float("inf")))  # type: ignore[arg-type]
        handle = await hold.opened(event(1))
        assert await read(handle) == ack(1)

    run(scenario)


def test_credentials_take_the_place_of_those_no_member_waits_on() -> None:
    def credentials(frame_id: str) -> CredentialsFrame:
        return CredentialsFrame(id=frame_id, signin=SettingSignin(setting="ACME"), secret=[], options={})

    async def scenario(hold: Hold) -> None:
        assert await hold.delivery.request(InterruptFrame(id="1", turn=1)) is None
        assert await hold.delivery.request(credentials("2")) is None
        assert await hold.delivery.request(credentials("3")) is None
        first = await hold.opened()
        assert [(await read(first))["id"] for _ in range(2)] == ["1", "3"]
        waiting = [asyncio.create_task(hold.delivery.request(credentials(frame_id))) for frame_id in ("4", "5")]
        assert [(await read(first))["id"] for _ in range(2)] == ["4", "5"]
        first.exit(0)
        second = await hold.relay(HELLO)
        assert [(await read(second))["id"] for _ in range(3)] == ["1", "4", "5"]
        send(second, TakenFrame(id="4"), TakenFrame(id="5"))
        assert await asyncio.gather(*waiting) == [TakenFrame(id="4"), TakenFrame(id="5")]

    run(scenario)


def test_a_cancelled_request_waits_no_more_and_its_late_reply_is_read() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        waiting.cancel()
        send(handle, TakenFrame(id="1"))
        with pytest.raises(asyncio.CancelledError):
            await waiting
        send(handle, event(1))
        assert await read(handle) == ack(1)

    run(scenario)


# --- The relays' end ------------------------------------------------------------------------


DEADLINE = SandboxExecTimeoutError(timeout_seconds=1, stdout_len=0, stderr_len=0)


@pytest.mark.parametrize("end", ["exit", "deadline", "failure", "bound"])
def test_a_relay_that_ends_after_a_frame_is_started_again_on_the_sandbox_as_it_now_is(end: str) -> None:
    async def scenario(hold: Hold) -> None:
        first = await hold.opened(event(1))
        await read(first)
        hold.runtime.compute = hold.sandbox = type(hold.sandbox)()
        if end == "bound":
            send(first, RelayEndFrame())
        if end == "deadline":
            first.fail(DEADLINE)
        elif end == "failure":
            first.fail(SandboxError("the exec was lost"))
        else:
            first.exit(0)
        second = await hold.relay(HELLO, event(2))
        assert await read(second) == ack(2)
        assert first.killed
        assert hold.kind.ends == []

    run(scenario)


def test_a_deadline_before_the_hello_starts_the_next_relay() -> None:
    async def scenario(hold: Hold) -> None:
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS))
        (await hold.relay()).fail(DEADLINE)
        await hold.relay(HELLO)
        assert await opening == HELLO

    run(scenario)


@pytest.mark.parametrize("fatal", [None, "ValueError: no"])
def test_a_refused_join_inside_the_hold_is_the_engines_end(fatal: str | None) -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        if fatal is not None:
            send(handle, FatalFrame(message=fatal))
        handle.exit(1)
        await hold.refuse()
        cause = await cause_of(waiting)
        assert isinstance(cause, EngineGoneError)
        assert (str(cause), cause.shut_down) == (fatal or ENGINE_ENDED, False)
        assert await hold.delivery.wait_end() is cause
        await hold.wait_closed()
        assert hold.kind.ends == [("engine_gone", fatal or ENGINE_ENDED)]
        assert not hold.delivery.is_open
        assert hold.sandbox.started.empty()
        # What went to the engine that ended is sent to no other.
        assert await hold.delivery.request(InterruptFrame(id="2", turn=2)) is None
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS))
        second = await hold.relay(HelloFrame(engine_id="next", sdk_version="1", state="idle"))
        await opening
        assert (await read(second))["id"] == "2"
        assert second.written.empty()

    run(scenario)


def test_a_relay_that_fails_before_the_hello_is_the_fault_and_not_the_engines_end() -> None:
    async def scenario(hold: Hold) -> None:
        for fail, cause in [
            (lambda relay: relay.exit(1), "exit status 1: "),
            (lambda relay: relay.fail(SandboxError("the exec was lost")), "the exec was lost"),
        ]:
            handle = await hold.opened()
            waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
            await read(handle)
            handle.exit(1)
            fail(await hold.relay())
            ended = await cause_of(waiting)
            assert isinstance(ended, RelayFailedError)
            assert (ended.code, str(ended)) == (
                "engine_protocol",
                f"the relay failed before the engine's hello: {cause}",
            )
            await hold.wait_closed()
            assert hold.kind.ends.pop() == ("protocol_fault", str(ended))
            assert hold.sandbox.started.empty()
        # The engine may live: what it did not take is sent to it again.
        assert (await read(await hold.opened()))["id"] == "1"

    run(scenario)


def test_a_relay_the_sandbox_does_not_start_is_the_fault_with_its_text() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        hold.sandbox.start_error = SandboxError("no exec")
        handle.exit(0)
        await hold.wait_closed()
        assert hold.kind.ends == [("protocol_fault", "the relay failed before the engine's hello: no exec")]

    run(scenario)


@pytest.mark.parametrize("fatal", [[], [FatalFrame(message="ValueError: no")]], ids=["silent", "fatal"])
def test_a_connection_closed_before_the_hello_is_joined_again(fatal: list[UpFrame]) -> None:
    async def scenario(hold: Hold) -> None:
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS))
        (await hold.relay(*fatal)).exit(0)
        await hold.relay(HELLO)
        assert await opening == HELLO

    run(scenario)


def test_an_open_whose_join_is_refused_raises_and_reports_nothing() -> None:
    async def scenario(hold: Hold) -> None:
        await hold.delivery.post(InterruptFrame(id="1", turn=1))
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS))
        (await hold.relay(FatalFrame(message="ValueError: no"))).exit(0)
        await hold.refuse()
        with pytest.raises(EngineGoneError, match=r"^ValueError: no$"):
            await opening
        assert not hold.delivery.is_open
        assert hold.kind.ends == []
        # No engine was sent the frame, so the next one is.
        assert (await read(await hold.opened()))["id"] == "1"

    run(scenario)


def test_an_open_answered_with_no_hello_raises_the_fault() -> None:
    async def scenario(hold: Hold) -> None:
        for frames, end, fault in [
            ([event(1)], lambda handle: None, "a frame before the engine's hello: event"),
            ([RelayEndFrame()], lambda handle: handle.exit(0), NO_FRAME_FITS),
            (
                [],
                lambda handle: handle.exit(137, output_truncated=True),
                f"the relay was killed before the engine's hello: {RELAY_KILLED}",
            ),
        ]:
            opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS))
            handle = await hold.relay(*frames)
            end(handle)
            with pytest.raises(ProtocolFault) as raised:
                await opening
            assert str(raised.value) == fault
            assert handle.killed
        assert hold.kind.ends == []

    run(scenario)


def test_a_fault_ends_the_relays_and_the_next_open_sends_what_was_not_taken() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        handle.send(frame_bytes(b"[]"))
        cause = await cause_of(waiting)
        assert isinstance(cause, RelayFailedError)
        assert (cause.code, str(cause)) == ("engine_protocol", "a frame's body is not a JSON object: []")
        await hold.wait_closed()
        assert hold.kind.ends == [("protocol_fault", "a frame's body is not a JSON object: []")]
        assert handle.killed
        assert hold.sandbox.started.empty()
        assert (await read(await hold.opened()))["id"] == "1"

    run(scenario)


def test_a_spilled_payload_that_cannot_be_read_is_the_fault() -> None:
    async def scenario(hold: Hold) -> None:
        body = (
            b'{"v":2,"type":"event","seq":1,"turn":1,"event":{"name":"message.final"},'
            b'"spilled":{"member":"event.data","path":".outbox/1/frames/1","bytes":2}}'
        )
        handle = await hold.opened()
        handle.send(frame_bytes(body))
        await hold.wait_closed()
        [(name, text)] = hold.kind.ends
        assert name == "protocol_fault"
        assert text.startswith("the spilled file .outbox/1/frames/1 could not be read: SandboxFileNotFoundError")

    run(scenario)


def test_a_spilled_payload_the_dropped_compute_cannot_give_ends_the_relays_with_the_hold() -> None:
    async def scenario(hold: Hold) -> None:
        body = (
            b'{"v":2,"type":"event","seq":1,"turn":1,"event":{"name":"message.final"},'
            b'"spilled":{"member":"event.data","path":".outbox/1/frames/1","bytes":2}}'
        )
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        hold.runtime.compute = None
        handle.send(frame_bytes(body))
        cause = await cause_of(waiting)
        assert isinstance(cause, HoldDroppedError)
        assert str(cause) == "session session-1 has no compute up"
        await hold.wait_closed()
        assert hold.kind.ends == []

    run(scenario)


def test_a_second_hello_is_the_fault() -> None:
    async def scenario(hold: Hold) -> None:
        await hold.opened(HELLO)
        await hold.wait_closed()
        assert hold.kind.ends == [("protocol_fault", "a frame out of its place: hello")]

    run(scenario)


def test_a_relay_that_carries_no_frame_past_its_hello_is_not_started_for_ever() -> None:
    async def scenario(hold: Hold) -> None:
        (await hold.opened(RelayEndFrame())).exit(0)
        await hold.wait_closed()
        assert hold.kind.ends == [("protocol_fault", NO_FRAME_FITS)]
        assert hold.sandbox.started.empty()

    run(scenario)


@pytest.mark.parametrize("goes_on", [True, False])
def test_a_killed_relay_is_told_and_the_kind_says_whether_the_next_is_started(goes_on: bool) -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.starts_the_next_relay = goes_on
        handle = await hold.opened(event(1))
        await read(handle)
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        handle.exit(137, output_truncated=True)
        if goes_on:
            second = await hold.relay(HELLO, TakenFrame(id="1"))
            assert (await read(second))["id"] == "1"
            assert await waiting == TakenFrame(id="1")
        else:
            cause = await cause_of(waiting)
            assert isinstance(cause, RelayFailedError)
            assert (cause.code, str(cause)) == ("relay_killed", RELAY_KILLED)
            await hold.wait_closed()
            assert hold.sandbox.started.empty()
        assert hold.kind.kills == [RELAY_KILLED]
        assert hold.kind.ends == []

    run(scenario)


@pytest.mark.parametrize(
    "frame", [event(1), CallFrame(seq=1, turn=1, call_id="c", name="relay_send", arguments={})], ids=["event", "call"]
)
def test_an_act_that_raises_ends_the_relays_with_its_frame_unanswered(frame: UpFrame) -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.act_error = RuntimeError("the log refused it")
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        send(handle, frame)
        assert await cause_of(waiting) is hold.kind.act_error
        await hold.wait_closed()
        assert hold.kind.ends == [("act_failed", "the log refused it")]
        assert handle.written.empty()
        hold.kind.act_error = None
        second = await hold.opened(frame, event(2))
        await read(second)
        while len(hold.kind.acted) < 3:
            await asyncio.sleep(0)
        assert hold.kind.acted == [frame, frame, event(2)]

    run(scenario)


def test_a_platform_that_refuses_the_failure_ends_the_relays(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refuse(self: FakeSessionRuntime, code: str, message: str) -> None:
        raise RuntimeError("the hold ended")

    monkeypatch.setattr(FakeSessionRuntime, "fail", _refuse)

    async def scenario(hold: Hold) -> None:
        handle = await hold.opened(FailFrame(seq=1, code="resume_failed", message="no"))
        await hold.wait_closed()
        assert hold.kind.ends == [("act_failed", "the hold ended")]
        assert handle.written.empty()

    run(scenario)


async def _end_by_refused_join(hold: Hold, handle: FakeExecHandle) -> None:
    handle.exit(0)
    await hold.refuse()


async def _end_by_second_hello(hold: Hold, handle: FakeExecHandle) -> None:
    send(handle, HELLO)


async def _end_by_failed_act(hold: Hold, handle: FakeExecHandle) -> None:
    hold.kind.act_error = RuntimeError("the log refused it")
    send(handle, event(1))


async def _end_by_kill_whose_report_raises(hold: Hold, handle: FakeExecHandle) -> None:
    hold.kind.kill_error = RuntimeError("the kill was not written")
    handle.exit(137, output_truncated=True)


@pytest.mark.parametrize(
    ("end", "report"),
    [
        (_end_by_refused_join, ("engine_gone", ENGINE_ENDED)),
        (_end_by_second_hello, ("protocol_fault", "a frame out of its place: hello")),
        (_end_by_failed_act, ("act_failed", "the log refused it")),
        (_end_by_kill_whose_report_raises, ("act_failed", "the kill was not written")),
    ],
    ids=["engine_gone", "protocol_fault", "act_failed", "relay_killed"],
)
def test_a_report_the_platform_refuses_is_logged_and_the_waiting_member_released(
    caplog: pytest.LogCaptureFixture,
    end: Callable[[Hold, FakeExecHandle], Coroutine[Any, Any, None]],
    report: tuple[str, str],
) -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.report_error = RuntimeError("the hold ended")
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        await end(hold, handle)
        assert str(await cause_of(waiting)) == report[1]
        await hold.wait_closed()
        assert hold.kind.ends == [report]
        assert hold.sandbox.started.empty()

    run(scenario)
    [record] = [record for record in caplog.records if record.levelname == "ERROR"]
    assert record.getMessage() == "session session-1: the end of the engine's relay was not reported"
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "the hold ended"


def test_after_the_shutdowns_result_the_relays_end_with_the_engine_and_nothing_is_reported() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        shutdown = asyncio.create_task(hold.delivery.request(ShutdownFrame(id="1")))
        answer = asyncio.create_task(hold.delivery.request(InterruptFrame(id="2", turn=1)))
        await read(handle)
        await read(handle)
        send(handle, result := ShutdownResultFrame(id="1", ok=True))
        assert await shutdown == result
        assert hold.delivery.is_open
        handle.exit(0)
        await hold.wait_closed()
        assert isinstance(await cause_of(answer), EngineGoneError)
        assert hold.sandbox.started.empty()
        assert hold.kind.ends == []
        assert (await hold.opened()).written.empty()

    run(scenario)


def test_a_refused_join_after_the_shutdown_was_sent_is_the_shutdowns_end_and_is_not_reported() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        shutdown = asyncio.create_task(hold.delivery.request(ShutdownFrame(id="1")))
        await read(handle)
        handle.exit(1)
        await hold.refuse()
        cause = await cause_of(shutdown)
        assert isinstance(cause, EngineGoneError)
        assert cause.shut_down
        await hold.wait_closed()
        assert hold.kind.ends == []

    run(scenario)


def test_a_frame_sent_between_two_relays_is_dropped_with_the_engine_whose_join_is_refused() -> None:
    async def scenario(hold: Hold) -> None:
        (await hold.opened()).exit(0)
        second = await hold.relay()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await asyncio.sleep(0)
        second.exit(3)
        assert isinstance(await cause_of(waiting), EngineGoneError)
        third = await hold.opened(event(1))
        assert await read(third) == ack(1)

    run(scenario)


def test_a_member_cancelled_as_the_relays_end_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)

        async def _kill() -> None:
            waiting.cancel()

        monkeypatch.setattr(handle, "kill", _kill)
        send(handle, HELLO)
        await hold.wait_closed()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert hold.kind.ends == [("protocol_fault", "a frame out of its place: hello")]

    run(scenario)


def test_a_reply_read_before_the_end_is_the_members() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        send(handle, TakenFrame(id="1"), HELLO)
        assert await waiting == TakenFrame(id="1")

    run(scenario)


# --- The hold's end -------------------------------------------------------------------------


def test_a_sandbox_the_platform_dropped_ends_the_relays_and_releases_who_waits() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        hold.runtime.compute = None
        handle.exit(0)
        cause = await cause_of(waiting)
        assert isinstance(cause, HoldDroppedError)
        assert str(cause) == "session session-1 has no compute up"
        await hold.wait_closed()
        assert hold.kind.ends == []
        with pytest.raises(HoldDroppedError):
            await hold.delivery.open(ATTACH, SETTINGS)

    run(scenario)


def test_a_close_ends_the_relay_and_releases_who_waits() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        await hold.delivery.close()
        assert handle.killed
        assert not hold.delivery.is_open
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        await hold.delivery.close()
        assert str(await cause_of(waiting)) == "the engine's relay was closed"
        assert handle.killed
        assert hold.kind.ends == []
        await hold.delivery.close()
        await hold.delivery.wait_end()

    run(scenario)


def test_a_close_right_after_the_open_ends_the_relay() -> None:
    async def scenario(hold: Hold) -> None:
        assert await hold.delivery.wait_end() is None
        engine = asyncio.create_task(hold.relay(HELLO))
        await hold.delivery.open(ATTACH, SETTINGS)
        await hold.delivery.close()
        assert (await engine).killed
        assert not hold.delivery.is_open
        assert str(await hold.delivery.wait_end()) == "the engine's relay was closed"

    run(scenario)


def test_a_cancelled_close_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        kill, killing, killed = handle.kill, asyncio.Event(), asyncio.Event()

        async def _slow_kill() -> None:
            killing.set()
            await killed.wait()
            await kill()

        monkeypatch.setattr(handle, "kill", _slow_kill)
        closing = asyncio.create_task(hold.delivery.close())
        await killing.wait()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        killed.set()
        await hold.wait_closed()
        assert handle.killed

    run(scenario)


def test_an_open_that_is_cancelled_leaves_no_relay() -> None:
    async def scenario(hold: Hold) -> None:
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS))
        handle = await hold.relay()
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert handle.killed
        assert not hold.delivery.is_open

    run(scenario)


def test_each_runtime_has_its_own_delivery_until_the_platform_drops_it() -> None:
    async def scenario() -> None:
        deliveries = Deliveries(Kind().acts())
        runtime, other = FakeSessionRuntime(), FakeSessionRuntime()
        delivery = deliveries.of(runtime)
        assert deliveries.of(runtime) is delivery
        assert deliveries.of(other) is not delivery
        sandbox = runtime.sandbox
        opening = asyncio.create_task(delivery.open(ATTACH, SETTINGS))
        handle = await sandbox.started.get()
        send(handle, HELLO, event(1))
        await opening
        assert (await read(handle))["type"] == "attach"
        assert await read(handle) == ack(1)
        del runtime
        gc.collect()
        assert str(await asyncio.wait_for(delivery.wait_end(), 5)) == "the engine's relay was closed"
        assert handle.killed
        with pytest.raises(HoldDroppedError, match=r"^the session's hold ended$"):
            await delivery.open(ATTACH, SETTINGS)

    asyncio.run(scenario())


async def joined(hold: Hold) -> tuple[FakeExecHandle, dict[str, Any]]:
    """The next relay the holder started, and its ``attach``."""
    handle = await asyncio.wait_for(hold.sandbox.started.get(), 5)
    return handle, await read(handle)


def test_a_new_relay_tells_the_engine_what_the_holder_has_of_its_frames() -> None:
    async def scenario(hold: Hold) -> None:
        first = await hold.opened(event(4), call(5), call(6), RelayEndFrame())
        first.exit(0)
        _, attach = await joined(hold)
        assert attach == {
            "type": "attach",
            "acknowledged": "life/4",
            "turn": None,
            "asks": [],
            "held": ["life/5", "life/6"],
        }

    run(scenario)


def test_an_answer_no_relay_took_goes_first_on_the_next_and_its_frame_is_held_until_then() -> None:
    async def scenario(hold: Hold) -> None:
        first = await hold.opened(call(5), RelayEndFrame())
        while not hold.kind.acted:
            await asyncio.sleep(0)
        for _ in range(10):  # The relay's end is read, its exec has not exited.
            await asyncio.sleep(0)
        await hold.delivery.answer("life/5", CallResultFrame(call_id="c5", ok=True, result=1))
        await hold.delivery.post(InterruptFrame(id="1", turn=1))
        assert first.written.empty()
        first.exit(0)
        second, attach = await joined(hold)
        assert attach["held"] == ["life/5"]
        send(second, HELLO)
        assert [(await read(second))["type"] for _ in range(2)] == ["call_result", "interrupt"]
        second.exit(0)
        _, attach = await joined(hold)
        assert attach["held"] == []

    run(scenario)


def test_an_answer_given_before_its_act_failed_goes_on_the_next_relay() -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.hold.clear()
        hold.kind.act_error = RuntimeError("the log refused it")
        first = await hold.opened(call(5))
        while not hold.kind.acted:
            await asyncio.sleep(0)
        first.exit(0)
        await hold.delivery.answer("life/5", CallResultFrame(call_id="c5", ok=True, result=1))
        hold.kind.hold.set()
        await hold.wait_closed()
        assert hold.kind.ends == [("act_failed", "the log refused it")]
        second = await hold.opened()
        assert (await read(second))["type"] == "call_result"

    run(scenario)


def test_a_relay_that_carries_figures_alone_is_not_started_for_ever() -> None:
    async def scenario(hold: Hold) -> None:
        figures = FiguresFrame(seq=1, turn=1, input_tokens=1, output_tokens=1, cost_usd=None)
        (await hold.opened(figures, RelayEndFrame())).exit(0)
        await hold.wait_closed()
        assert hold.kind.ends == [("protocol_fault", NO_FRAME_FITS)]
        assert hold.sandbox.started.empty()

    run(scenario)
