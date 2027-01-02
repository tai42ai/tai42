"""The holder's side of the delivery rule: what is kept, sent again, acted on once, and each way the relays end."""

from __future__ import annotations

import asyncio
import gc
import logging
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    ErrorEvent,
    HoldEnded,
    KindEvent,
    KindFailure,
    ResolvedInput,
    RuntimeRefused,
    SessionRuntime,
)
from tai42_contract.sandbox import SandboxError, SandboxExecTimeoutError

from tai42_agents.claude_code import ClaudeCodeKind
from tai42_agents.claude_code.engine.codec import ProtocolFault, frame_bytes, frame_id
from tai42_agents.claude_code.engine.error_codes import ErrorCode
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
    OpenTurn,
    RaisedAsk,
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
from tai42_agents.claude_code.kind import delivery
from tai42_agents.claude_code.kind.delivery import (
    ENGINE_ENDED,
    RELAY_KILLED,
    Delivery,
    DeliveryActs,
    DeliveryEndedError,
    EngineGoneError,
    HoldDroppedError,
    RelayFailedError,
    UnsendableFrameError,
)
from tai42_agents.claude_code.kind.relay import RelaySettings

from ._kind_engine import LOOK, REFUSED, read, send, started, usage
from ._session_runtime_fake import SESSION_HOME, FakeExecHandle, FakeSessionRuntime, exited
from ._waits import DEADLINE_SECONDS, let_run, until

SETTINGS = RelaySettings(frame_max_bytes=10_000, exec_output_bytes=50_000, exec_timeout_seconds=60)
ATTACH = AttachFrame(acknowledged="life/3", turn=None, asks=[], held=[])
HELLO = HelloFrame(engine_id="life", sdk_version="1", state="idle", unanswered=[])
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
        self.act_error: BaseException | None = None
        self.fail_error: Exception | None = None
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
        if self.fail_error is not None:
            raise self.fail_error
        await runtime.fail(frame.code, frame.message)

    async def _ended(self, name: str, cause: object) -> None:
        self.ends.append((name, str(cause)))
        if self.report_error is not None:
            raise self.report_error

    async def engine_gone(self, runtime: SessionRuntime, message: str) -> None:
        await self._ended("engine_gone", message)

    async def relays_failed(self, runtime: SessionRuntime, code: ErrorCode, message: str) -> None:
        await self._ended(code, message)

    async def act_failed(self, runtime: SessionRuntime, error: BaseException) -> None:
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
            relays_failed=self.relays_failed,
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
        handle = await asyncio.wait_for(self.sandbox.started.get(), DEADLINE_SECONDS)
        assert (await read(handle))["type"] == "attach"
        send(handle, *frames)
        return handle

    async def opened(self, *frames: UpFrame) -> FakeExecHandle:
        opening = asyncio.create_task(self.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        handle = await self.relay(HELLO, *frames)
        assert await opening == HELLO
        return handle

    async def refuse(self) -> None:
        """The next relay's join is refused."""
        (await self.relay()).exit(REFUSED)

    async def wait_closed(self) -> None:
        """The relays ended for good and the end's report was made."""
        await asyncio.wait_for(self.delivery.wait_end(), DEADLINE_SECONDS)
        await let_run(10)


def hello(*unanswered: str) -> HelloFrame:
    """The ``hello`` of an engine that has not read the answers to these frames."""
    return HelloFrame(engine_id="life", sdk_version="1", state="idle", unanswered=list(unanswered))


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


async def cause_of(waiting: asyncio.Task[Any]) -> BaseException:
    with pytest.raises(DeliveryEndedError) as raised:
        await asyncio.wait_for(waiting, DEADLINE_SECONDS)
    assert str(raised.value) == str(raised.value.cause)
    return raised.value.cause


# --- Up frames ------------------------------------------------------------------------------


def test_the_attach_is_the_relays_first_frame_and_the_hello_is_given() -> None:
    async def scenario(hold: Hold) -> None:
        assert not hold.delivery.is_open
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        handle = await asyncio.wait_for(hold.sandbox.started.get(), DEADLINE_SECONDS)
        assert await read(handle) == {"type": "attach", "acknowledged": "life/3", "turn": None, "asks": [], "held": []}
        send(handle, HELLO)
        assert await opening == HELLO
        assert hold.delivery.is_open
        with pytest.raises(RuntimeError, match=r"^the session's relay is open$"):
            await hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME)

    run(scenario)


def test_an_event_is_acknowledged_once_its_act_returned_and_before_the_next_is_read() -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.hold.clear()
        handle = await hold.opened(event(1), TurnDoneFrame(seq=2, turn=1))
        await until(lambda: hold.kind.acted)
        assert hold.kind.acted == [event(1)]
        assert handle.written.empty()
        hold.kind.hold.set()
        assert [await read(handle), await read(handle)] == [ack(1), ack(2)]
        assert hold.kind.acted == [event(1), TurnDoneFrame(seq=2, turn=1)]

    run(scenario)


def test_a_frame_presented_again_is_acknowledged_again_and_acted_on_once() -> None:
    fail = FailFrame(seq=2, code="resume_failed", message="no")

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(event(1), fail)
        assert [await read(first), await read(first)] == [ack(1), ack(2)]
        first.exit(0)
        second = await hold.relay(HELLO, event(1), fail)
        assert [await read(second), await read(second)] == [ack(1), ack(2)]
        assert hold.kind.acted == [event(1)]
        assert hold.runtime.failures == [("resume_failed", "no")]

    run(scenario)


def test_an_answer_the_engine_did_not_read_is_sent_again_until_it_did() -> None:
    frames = [
        AskFrame(seq=1, turn=1, question="Go on?", answer_format="text"),
        EngineTurnFrame(seq=2, kind=None),
        call(3),
        DescribeFrame(seq=4, name="relay_send"),
        call(5),
    ]
    answers = [
        AskRaisedFrame(seq=1, ask_id="a"),
        TurnOpenedFrame(seq=2, turn=7),
        CallResultFrame(call_id="c3", ok=True, result=1),
        DescribeResultFrame(name="relay_send", error="no"),
    ]
    lost = ["life/1", "life/2", "life/3", "life/4"]

    async def scenario(hold: Hold) -> None:
        relay = await hold.opened(*frames)
        await until(lambda: len(hold.kind.acted) >= len(frames))
        for frame, answer in zip(frames, answers, strict=False):
            await hold.delivery.answer(asked(frame), answer)
        sent = [await read(relay) for _ in answers]
        for _ in range(2):
            relay.exit(0)
            relay, attach = await joined(hold)
            assert attach["held"] == [*lost, "life/5"]
            send(relay, hello(*lost, "life/5"))
            assert [await read(relay) for _ in answers] == sent
        relay.exit(0)
        relay, _ = await joined(hold)
        send(relay, hello("life/4", "life/5"))
        assert await read(relay) == sent[3]
        relay.exit(0)
        _, attach = await joined(hold)
        assert attach["held"] == ["life/4", "life/5"]
        assert hold.kind.acted == frames

    run(scenario)


def test_figures_are_handed_each_time_and_acknowledged_by_nothing() -> None:
    figures = FiguresFrame(seq=1, turn=1, input_tokens=1, output_tokens=None, cost_usd=None)

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(figures, event(4))
        assert await read(first) == ack(4)
        first.exit(0)
        second = await hold.relay(HELLO, figures, event(5))
        assert await read(second) == ack(5)
        assert hold.kind.acted == [figures, event(4), figures, event(5)]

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
        await until(lambda: len(hold.kind.acted) >= 2)
        first.exit(0)
        await hold.refuse()
        await hold.wait_closed()
        await hold.delivery.answer(asked(old_call), CallResultFrame(call_id="old", ok=True, result=None))
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        second = await hold.relay(
            HelloFrame(engine_id="next", sdk_version="1", state="idle", unanswered=[]), new_call, new_ask
        )
        await opening
        await until(lambda: len(hold.kind.acted) >= 4)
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


@pytest.mark.parametrize("sent", ["before the relay ends", "between two relays", "on the next relay"])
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
        await until(lambda: hold.kind.acted)
        # Lost with the first relay.
        await hold.delivery.answer(asked(asking), told)
        if sent == "before the relay ends":
            await hold.delivery.post(naming)
        first.exit(0)
        second = await hold.relay()
        if sent == "between two relays":
            await hold.delivery.post(naming)
        send(second, hello("life/1"))
        assert (await read(second))["type"] == telling
        if sent == "on the next relay":
            await hold.delivery.post(naming)
        assert (await read(second))["type"] == naming.type
        assert hold.kind.acted == [asking]

    run(scenario)


def test_an_answer_given_while_the_relay_is_joined_is_lost_neither_before_nor_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(hold: Hold) -> None:
        first = await hold.opened(call(1), call(2))
        await until(lambda: len(hold.kind.acted) >= 2)
        await hold.delivery.answer("life/1", CallResultFrame(call_id="c1", ok=True, result=1))
        first.exit(0)
        second, _ = await joined(hold)
        written, takes = second.write_stdin, asyncio.Event()

        async def write_slowly(data: bytes) -> None:
            await written(data)
            await takes.wait()

        monkeypatch.setattr(second, "write_stdin", write_slowly)
        send(second, hello("life/1", "life/2"))
        assert (await read(second))["call_id"] == "c1"
        answering = asyncio.create_task(
            hold.delivery.answer("life/2", CallResultFrame(call_id="c2", ok=True, result=2))
        )
        await asyncio.sleep(0)
        takes.set()
        await answering
        assert (await read(second))["call_id"] == "c2"
        assert second.written.empty()

    run(scenario)


def test_an_engine_is_told_nothing_of_what_another_asked() -> None:
    ask = AskFrame(seq=1, turn=1, question="Go on?", answer_format="text")

    async def scenario(hold: Hold) -> None:
        first = await hold.opened(ask)
        await until(lambda: hold.kind.acted)
        await hold.delivery.answer(asked(ask), AskRaisedFrame(seq=1, ask_id="a"))
        await hold.delivery.post(AnswerFrame(id="1", ask_id="b", outcome="expired"))
        await hold.delivery.post(ShutdownFrame(id="2"))
        assert [(await read(first))["type"] for _ in range(3)] == ["ask_raised", "answer", "shutdown"]
        first.exit(0)
        second = await hold.relay(HelloFrame(engine_id="other", sdk_version="1", state="idle", unanswered=[]), event(1))
        assert await read(second) == ack(1)

    run(scenario)


def test_a_down_frame_json_has_no_form_for_is_not_kept() -> None:
    async def scenario(hold: Hold) -> None:
        with pytest.raises(UnsendableFrameError):
            await hold.delivery.post(AnswerFrame(id="1", ask_id="a", outcome="answered", answer=float("inf")))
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
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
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
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        second = await hold.relay(HelloFrame(engine_id="next", sdk_version="1", state="idle", unanswered=[]))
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
            assert hold.kind.ends.pop() == ("engine_protocol", str(ended))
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
        assert hold.kind.ends == [("engine_protocol", "the relay failed before the engine's hello: no exec")]

    run(scenario)


@pytest.mark.parametrize("fatal", [[], [FatalFrame(message="ValueError: no")]], ids=["silent", "fatal"])
def test_a_connection_closed_before_the_hello_is_joined_again(fatal: list[UpFrame]) -> None:
    async def scenario(hold: Hold) -> None:
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        (await hold.relay(*fatal)).exit(0)
        await hold.relay(HELLO)
        assert await opening == HELLO

    run(scenario)


def test_an_open_whose_join_is_refused_raises_and_reports_nothing() -> None:
    async def scenario(hold: Hold) -> None:
        await hold.delivery.post(InterruptFrame(id="1", turn=1))
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        (await hold.relay(FatalFrame(message="ValueError: no"))).exit(0)
        await hold.refuse()
        with pytest.raises(EngineGoneError, match=r"^ValueError: no$"):
            await opening
        assert not hold.delivery.is_open
        assert not hold.delivery.left_engine_up
        assert hold.kind.ends == []
        # No engine was sent the frame, so the next one is.
        assert (await read(await hold.opened()))["id"] == "1"

    run(scenario)


def test_an_open_looks_for_the_engines_socket_first_and_no_socket_is_the_engines_end() -> None:
    async def scenario(hold: Hold) -> None:
        relay = await hold.opened()
        relay.send(b"no frame\n")
        await hold.wait_closed()
        assert hold.delivery.left_engine_up
        reported = list(hold.kind.ends)
        hold.sandbox.on_exec = lambda _: exited(1)
        with pytest.raises(EngineGoneError, match=f"^{ENGINE_ENDED}$"):
            await hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME)
        assert [call.argv for call in hold.sandbox.execs] == [LOOK, LOOK]
        assert hold.sandbox.started.empty()
        assert not hold.delivery.left_engine_up
        assert hold.kind.ends == reported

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
            opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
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
        assert hold.kind.ends == [("engine_protocol", "a frame's body is not a JSON object: []")]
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
        assert name == "engine_protocol"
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
        assert hold.kind.ends == [("engine_protocol", "a frame out of its place: hello")]

    run(scenario)


def test_a_relay_that_carries_no_frame_past_its_hello_is_not_started_for_ever() -> None:
    async def scenario(hold: Hold) -> None:
        (await hold.opened(RelayEndFrame())).exit(0)
        await hold.wait_closed()
        assert hold.kind.ends == [("engine_protocol", NO_FRAME_FITS)]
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
        assert hold.kind.ends == ([] if goes_on else [("relay_killed", RELAY_KILLED)])

    run(scenario)


async def _killed_between_turns(
    monkeypatch: pytest.MonkeyPatch, kind: ClaudeCodeKind, rt: FakeSessionRuntime
) -> tuple[FakeExecHandle, asyncio.Event]:
    """A relay killed with no turn open, its close waiting for the event."""
    relay = await started(kind, rt)
    closing, release = asyncio.Event(), asyncio.Event()
    kill = relay.kill

    async def held_kill() -> None:
        closing.set()
        await release.wait()
        await kill()

    monkeypatch.setattr(relay, "kill", held_kill)
    relay.exit(137, output_truncated=True)
    await closing.wait()
    return relay, release


@pytest.mark.usefixtures("claude_deployment")
def test_a_turn_that_opens_as_a_killed_relay_ends_the_relays_is_ended_failed_and_is_never_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        kind, rt = ClaudeCodeKind(), FakeSessionRuntime()
        _, release = await _killed_between_turns(monkeypatch, kind, rt)

        async def events() -> list[KindEvent]:
            return [event async for event in kind.turn(rt, ResolvedInput(turn=3, text="Go"))]

        running = asyncio.create_task(events())
        await let_run(10)
        release.set()
        failure = KindFailure(code="relay_killed", message=RELAY_KILLED, fails_turn=True)
        assert await running == [ErrorEvent(data=failure), usage(None)]
        assert rt.failures == []
        later = await started(kind, rt)
        await let_run(10)
        assert later.written.empty()

    asyncio.run(asyncio.wait_for(scenario(), DEADLINE_SECONDS))


@pytest.mark.usefixtures("claude_deployment")
def test_the_relays_have_ended_when_a_killed_relay_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        kind, rt = ClaudeCodeKind(), FakeSessionRuntime()
        reporting, release = asyncio.Event(), asyncio.Event()

        async def held_fail(code: str, message: str) -> None:
            reporting.set()
            await release.wait()

        monkeypatch.setattr(rt, "fail", held_fail)
        relay = await started(kind, rt)
        relay.exit(137, output_truncated=True)
        await reporting.wait()
        with pytest.raises(RuntimeError, match=r"^the engine's relay is not open$"):
            await anext(aiter(kind.turn(rt, ResolvedInput(turn=3, text="Go"))))
        release.set()

    asyncio.run(asyncio.wait_for(scenario(), DEADLINE_SECONDS))


class _OddEnd(BaseException):
    """An end of an act that is no ``Exception``, and none asyncio raises out of the loop."""


@pytest.mark.parametrize(
    "frame", [event(4), CallFrame(seq=4, turn=1, call_id="c", name="relay_send", arguments={})], ids=["event", "call"]
)
@pytest.mark.parametrize(
    "failure", [RuntimeError("the log refused it"), _OddEnd("an odd end")], ids=["failure", "no_exception"]
)
def test_an_act_that_raises_ends_the_relays_with_its_frame_unanswered(frame: UpFrame, failure: BaseException) -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.act_error = failure
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        send(handle, frame)
        assert await cause_of(waiting) is failure
        await hold.wait_closed()
        assert hold.kind.ends == [("act_failed", str(failure))]
        assert handle.written.empty()
        hold.kind.act_error = None
        second = await hold.opened(frame, event(5))
        await read(second)
        await until(lambda: len(hold.kind.acted) >= 3)
        assert hold.kind.acted == [frame, frame, event(5)]

    run(scenario)


async def _raise(failure: BaseException) -> None:
    raise failure


async def _when(failing: asyncio.Future[None]) -> None:
    await failing


async def _acting_on(hold: Hold, handle: FakeExecHandle, frame: UpFrame) -> str:
    """Send ``frame`` and wait until the kind acted on it; its id."""
    send(handle, frame)
    await until(lambda: frame in hold.kind.acted)
    return asked(frame)


def _logged_failures(caplog: pytest.LogCaptureFixture, failure: BaseException) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.exc_info and record.exc_info[1] is failure]


@pytest.mark.parametrize(
    ("failure", "report"),
    [
        (RuntimeError("the platform broke"), ("act_failed", "the platform broke")),
        (
            ProtocolFault("an answer format of no kind", b"riddle"),
            ("engine_protocol", "an answer format of no kind: riddle"),
        ),
        (_OddEnd("an odd end"), ("act_failed", "an odd end")),
    ],
    ids=["failure", "protocol_fault", "no_exception"],
)
def test_an_act_beside_the_reading_that_fails_ends_the_relays_as_an_act_that_raises(
    failure: BaseException, report: tuple[str, str]
) -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        frame_of = await _acting_on(hold, handle, call(1))
        hold.delivery.act_beside(frame_of, _raise(failure))
        assert str(await cause_of(waiting)) == report[1]
        await hold.wait_closed()
        assert hold.kind.ends == [report]
        assert handle.killed
        assert await hold.delivery.wait_unreported_end() is None
        # Unanswered, the frame is not held: the engine presents it again.
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        second = await asyncio.wait_for(hold.sandbox.started.get(), DEADLINE_SECONDS)
        assert (await read(second))["held"] == []
        send(second, HELLO, call(1))
        await opening
        await until(lambda: len(hold.kind.acted) == 2)

    run(scenario)


def test_an_act_beside_the_reading_that_fails_once_the_relays_ended_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failure = RuntimeError("the platform broke")

    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        failing = asyncio.get_running_loop().create_future()
        hold.delivery.act_beside(await _acting_on(hold, handle, call(1)), _when(failing))
        await hold.delivery.close()
        failing.set_exception(failure)
        await let_run(10)
        assert hold.kind.ends == []

    with caplog.at_level(logging.ERROR):
        run(scenario)
    assert _logged_failures(caplog, failure) == ["the act on life/1 failed with the engine's relays ending or ended"]


def test_an_act_of_an_engine_replaced_since_that_fails_is_logged_and_the_relays_go_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failure = RuntimeError("the first life's call broke")

    async def scenario(hold: Hold) -> None:
        first = await hold.opened()
        failing = asyncio.get_running_loop().create_future()
        hold.delivery.act_beside(await _acting_on(hold, first, call(1)), _when(failing))
        first.exit(1)
        second = await hold.relay(HelloFrame(engine_id="next", sdk_version="1", state="idle", unanswered=[]))
        await let_run(10)
        failing.set_exception(failure)
        await let_run(10)
        assert hold.delivery.is_open
        assert not second.killed
        assert hold.kind.ends == []

    with caplog.at_level(logging.ERROR):
        run(scenario)
    assert _logged_failures(caplog, failure) == ["the act on life/1 failed with no engine waiting for its answer"]


def test_an_act_that_fails_after_a_rejoin_to_its_engine_ends_that_opens_relays() -> None:
    failure = RuntimeError("the platform broke")

    async def scenario(hold: Hold) -> None:
        first = await hold.opened()
        failing = asyncio.get_running_loop().create_future()
        frame_of = await _acting_on(hold, first, call(1))
        hold.delivery.act_beside(frame_of, _when(failing))
        await hold.delivery.close()
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        second = await asyncio.wait_for(hold.sandbox.started.get(), DEADLINE_SECONDS)
        assert (await read(second))["held"] == [frame_of]
        send(second, hello(frame_of))
        await opening
        failing.set_exception(failure)
        await hold.wait_closed()
        assert hold.kind.ends == [("act_failed", "the platform broke")]
        assert second.killed

    run(scenario)


@pytest.mark.parametrize("close_first", [False, True], ids=["failure_then_close", "close_then_failure"])
def test_an_act_that_fails_beside_a_close_is_logged_and_the_close_is_the_end(
    caplog: pytest.LogCaptureFixture, close_first: bool
) -> None:
    failure = RuntimeError("the platform broke")

    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        hold.delivery.act_beside(await _acting_on(hold, handle, call(1)), _raise(failure))
        if not close_first:
            # The failure's cancel of the reading is made, and the reading has not run since.
            await asyncio.sleep(0)
        await hold.delivery.close()
        assert isinstance(await hold.delivery.wait_end(), HoldDroppedError)
        await let_run(10)
        assert hold.kind.ends == []

    with caplog.at_level(logging.ERROR):
        run(scenario)
    assert _logged_failures(caplog, failure) == ["an act failed as the session's hold ended the engine's relays"]


async def _cut_beside_as_the_hold_ends(hold: Hold, frame_of: str, cut: HoldEnded) -> None:
    hold.delivery.act_beside(frame_of, _raise(cut))
    hold.runtime.end_hold()


async def _cut_beside_once_the_hold_ended(hold: Hold, frame_of: str, cut: HoldEnded) -> None:
    failing = asyncio.get_running_loop().create_future()
    hold.delivery.act_beside(frame_of, _when(failing))
    hold.runtime.end_hold()
    await hold.delivery.wait_end()
    failing.set_exception(cut)


@pytest.mark.parametrize(
    "cut",
    [_cut_beside_as_the_hold_ends, _cut_beside_once_the_hold_ended],
    ids=["as_the_hold_ends", "once_the_hold_ended"],
)
def test_an_act_beside_the_reading_the_holds_end_cuts_is_logged_as_the_holds_end(
    caplog: pytest.LogCaptureFixture, cut: Callable[[Hold, str, HoldEnded], Coroutine[Any, Any, None]]
) -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        await cut(hold, await _acting_on(hold, handle, call(1)), HoldEnded("the hold ended"))
        assert isinstance(await hold.delivery.wait_end(), HoldDroppedError)
        await let_run(10)
        assert hold.kind.ends == []
        assert handle.killed

    with caplog.at_level(logging.INFO):
        run(scenario)
    assert _delivery_records(caplog) == [("INFO", "the engine's relay ended with the session's hold: the hold ended")]


def test_an_act_of_an_engine_replaced_since_that_the_holds_end_cuts_is_logged_as_the_holds_end(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario(hold: Hold) -> None:
        first = await hold.opened()
        failing = asyncio.get_running_loop().create_future()
        hold.delivery.act_beside(await _acting_on(hold, first, call(1)), _when(failing))
        first.exit(1)
        second = await hold.relay(HelloFrame(engine_id="next", sdk_version="1", state="idle", unanswered=[]))
        await let_run(10)
        hold.runtime.end_hold()
        failing.set_exception(HoldEnded("the hold ended"))
        assert isinstance(await hold.delivery.wait_end(), HoldDroppedError)
        await let_run(10)
        assert hold.kind.ends == []
        assert second.killed

    with caplog.at_level(logging.INFO):
        run(scenario)
    assert _delivery_records(caplog) == [("INFO", "the engine's relay ended with the session's hold: the hold ended")]


def _delivery_records(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [(record.levelname, record.getMessage()) for record in caplog.records if record.name == delivery.__name__]


async def _cut_act(hold: Hold, handle: FakeExecHandle, frame: UpFrame) -> None:
    hold.kind.act_error = HoldEnded("the hold ended")
    send(handle, frame)


async def _cut_event(hold: Hold, handle: FakeExecHandle) -> None:
    await _cut_act(hold, handle, event(1))


async def _cut_call(hold: Hold, handle: FakeExecHandle) -> None:
    await _cut_act(hold, handle, call(1))


async def _cut_fail(hold: Hold, handle: FakeExecHandle) -> None:
    hold.kind.fail_error = HoldEnded("the hold ended")
    send(handle, FailFrame(seq=1, code="resume_failed", message="no"))


async def _cut_kill_report(hold: Hold, handle: FakeExecHandle) -> None:
    hold.kind.kill_error = HoldEnded("the hold ended")
    handle.exit(137, output_truncated=True)


@pytest.mark.parametrize(
    "cut", [_cut_event, _cut_call, _cut_fail, _cut_kill_report], ids=["event", "call", "fail", "relay_killed"]
)
def test_an_act_the_hold_end_cuts_is_answered_nothing_and_reported_to_none(
    caplog: pytest.LogCaptureFixture, cut: Callable[[Hold, FakeExecHandle], Coroutine[Any, Any, None]]
) -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        await cut(hold, handle)
        cause = await cause_of(waiting)
        assert isinstance(cause, HoldDroppedError)
        assert str(cause) == "the hold ended"
        await hold.wait_closed()
        assert hold.kind.ends == []
        assert hold.runtime.failures == []
        assert hold.runtime.gone == []
        assert handle.written.empty()
        assert hold.sandbox.started.empty()

    run(scenario)
    assert [record for record in caplog.records if record.levelname == "ERROR"] == []


def test_a_failure_whose_report_raises_ends_the_relays(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(self: FakeSessionRuntime, code: str, message: str) -> None:
        raise RuntimeError("the store is down")

    monkeypatch.setattr(FakeSessionRuntime, "fail", _raise)

    async def scenario(hold: Hold) -> None:
        handle = await hold.opened(FailFrame(seq=1, code="resume_failed", message="no"))
        await hold.wait_closed()
        assert hold.kind.ends == [("act_failed", "the store is down")]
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


_REPORTED_ENDS = pytest.mark.parametrize(
    ("end", "report"),
    [
        (_end_by_refused_join, ("engine_gone", ENGINE_ENDED)),
        (_end_by_second_hello, ("engine_protocol", "a frame out of its place: hello")),
        (_end_by_failed_act, ("act_failed", "the log refused it")),
        (_end_by_kill_whose_report_raises, ("act_failed", "the kill was not written")),
    ],
    ids=["engine_gone", "protocol_fault", "act_failed", "relay_killed"],
)


@_REPORTED_ENDS
def test_a_report_the_platform_refuses_is_logged_and_the_waiting_member_released(
    caplog: pytest.LogCaptureFixture,
    end: Callable[[Hold, FakeExecHandle], Coroutine[Any, Any, None]],
    report: tuple[str, str],
) -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.report_error = RuntimeRefused("no report of an engine's end is taken")
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        await end(hold, handle)
        assert str(await cause_of(waiting)) == report[1]
        await hold.wait_closed()
        assert hold.kind.ends == [report]
        assert hold.sandbox.started.empty()
        assert await hold.delivery.wait_unreported_end() is None

    run(scenario)
    [record] = [record for record in caplog.records if record.levelname == "ERROR"]
    assert record.getMessage() == "session session-1: the end of the engine's relay was not reported"
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "no report of an engine's end is taken"


@_REPORTED_ENDS
def test_a_report_the_hold_end_cuts_ends_the_relays_and_is_logged_as_cut(
    caplog: pytest.LogCaptureFixture,
    end: Callable[[Hold, FakeExecHandle], Coroutine[Any, Any, None]],
    report: tuple[str, str],
) -> None:
    caplog.set_level(logging.INFO, logger="tai42_agents.claude_code.kind.delivery")

    async def scenario(hold: Hold) -> None:
        hold.kind.report_error = HoldEnded("the hold ended")
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        await end(hold, handle)
        assert str(await cause_of(waiting)) == report[1]
        await hold.wait_closed()
        assert hold.kind.ends == [report]
        assert hold.sandbox.started.empty()

    run(scenario)
    assert [record for record in caplog.records if record.levelname == "ERROR"] == []
    assert [record.getMessage() for record in caplog.records if record.levelname == "INFO"] == [
        f"session session-1: the engine's relay ended ({report[1]}), and its report was cut by the hold's end: "
        "the hold ended"
    ]


@_REPORTED_ENDS
def test_a_report_that_fails_with_no_refusal_is_raised_and_the_waiting_member_released(
    caplog: pytest.LogCaptureFixture,
    end: Callable[[Hold, FakeExecHandle], Coroutine[Any, Any, None]],
    report: tuple[str, str],
) -> None:
    raised: list[BaseException] = []

    async def scenario(hold: Hold) -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, context: raised.append(context["exception"]))
        hold.kind.report_error = KeyError("the report broke")
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        await end(hold, handle)
        assert str(await cause_of(waiting)) == report[1]
        await hold.wait_closed()
        assert hold.kind.ends == [report]
        gc.collect()
        assert raised == [hold.kind.report_error]

    run(scenario)
    assert [record for record in caplog.records if record.levelname == "ERROR"] == []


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
        assert await hold.delivery.wait_unreported_end() is cause

    run(scenario)


def test_an_end_inside_end_unreported_reaches_no_act_and_is_waited_for_as_unreported() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        with hold.delivery.end_unreported():
            handle.exit(1)
            await hold.refuse()
            await hold.wait_closed()
        assert hold.kind.ends == []
        cause = await hold.delivery.wait_unreported_end()
        assert isinstance(cause, EngineGoneError)
        assert not cause.shut_down

    run(scenario)


def test_a_frame_sent_between_two_relays_is_dropped_with_the_engine_whose_join_is_refused() -> None:
    async def scenario(hold: Hold) -> None:
        (await hold.opened()).exit(0)
        second = await hold.relay()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await asyncio.sleep(0)
        second.exit(REFUSED)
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
        assert hold.kind.ends == [("engine_protocol", "a frame out of its place: hello")]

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
            await hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME)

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
        await hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME)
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
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        handle = await hold.relay()
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert handle.killed
        assert not hold.delivery.is_open

    run(scenario)


def test_a_hold_that_ends_ends_its_relays_unreported_and_releases_who_waits() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        waiting = asyncio.create_task(hold.delivery.request(InterruptFrame(id="1", turn=1)))
        await read(handle)
        hold.runtime.end_hold()
        cause = await cause_of(waiting)
        assert isinstance(cause, HoldDroppedError)
        await hold.wait_closed()
        assert handle.killed
        assert hold.kind.ends == []
        assert hold.sandbox.started.empty()
        with pytest.raises(HoldDroppedError, match=r"^the session's hold ended$"):
            await hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME)
        assert hold.sandbox.started.empty()

    run(scenario)


def test_a_relay_that_ends_once_the_hold_ended_is_not_started_again() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        handle.exit(0)
        hold.runtime.end_hold()
        assert isinstance(await asyncio.wait_for(hold.delivery.wait_end(), DEADLINE_SECONDS), HoldDroppedError)
        await let_run(10)
        assert hold.sandbox.started.empty()
        assert hold.kind.ends == []

    run(scenario)


def test_an_open_waiting_for_the_hello_ends_with_the_hold() -> None:
    async def scenario(hold: Hold) -> None:
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        handle = await asyncio.wait_for(hold.sandbox.started.get(), DEADLINE_SECONDS)
        hold.runtime.end_hold()
        with pytest.raises(HoldDroppedError, match=r"^the session's hold ended$"):
            await asyncio.wait_for(opening, DEADLINE_SECONDS)
        assert handle.killed
        assert not hold.delivery.is_open

    run(scenario)


def test_an_event_whose_act_returns_after_the_hold_ended_is_not_acknowledged() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        hold.kind.hold.clear()
        send(handle, event(1))
        await until(lambda: hold.kind.acted)
        # The act returns before the reading is told of the hold's end.
        hold.kind.hold.set()
        hold.runtime.end_hold()
        assert isinstance(await asyncio.wait_for(hold.delivery.wait_end(), DEADLINE_SECONDS), HoldDroppedError)
        assert handle.written.empty()
        assert hold.kind.ends == []

    run(scenario)


def test_a_frame_read_once_the_hold_ended_is_not_acted_on() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened(event(1))
        assert await read(handle) == ack(1)
        send(handle, event(2), call(3))
        hold.runtime.end_hold()
        assert isinstance(await asyncio.wait_for(hold.delivery.wait_end(), DEADLINE_SECONDS), HoldDroppedError)
        assert hold.kind.acted == [event(1)]
        assert handle.written.empty()

    run(scenario)


def test_an_answer_given_once_the_hold_ended_is_not_written() -> None:
    async def scenario(hold: Hold) -> None:
        handle = await hold.opened()
        asking = call(1)
        send(handle, asking)
        await until(lambda: hold.kind.acted)
        hold.runtime.end_hold()
        await hold.delivery.answer(asked(asking), CallResultFrame(call_id="c1", ok=True, result="sent"))
        await asyncio.wait_for(hold.delivery.wait_end(), DEADLINE_SECONDS)
        assert handle.written.empty()

    run(scenario)


async def joined(hold: Hold) -> tuple[FakeExecHandle, dict[str, Any]]:
    """The next relay the holder started, and its ``attach``."""
    handle = await asyncio.wait_for(hold.sandbox.started.get(), DEADLINE_SECONDS)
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


async def lose_relays_after_event_6(hold: Hold, *asking: UpFrame) -> None:
    """End the relays by the failed act of the event after event 6 and ``asking``, which were acted on."""
    first = await hold.opened(event(4), event(5), event(6), *asking)
    await until(lambda: len(hold.kind.acted) == 3 + len(asking))
    hold.kind.act_error = RuntimeError("the act broke after its write")
    send(first, event(7 + len(asking)))
    await hold.wait_closed()
    hold.kind.act_error = None


async def reopened(hold: Hold, attach: AttachFrame, *frames: UpFrame) -> tuple[FakeExecHandle, dict[str, Any]]:
    """The relays opened again with ``attach``: the first, and the ``attach`` it began with."""
    opening = asyncio.create_task(hold.delivery.open(attach, SETTINGS, home=SESSION_HOME))
    handle, sent = await joined(hold)
    send(handle, HELLO, *frames)
    await opening
    return handle, sent


def test_a_frame_the_log_holds_past_the_last_act_that_returned_is_acknowledged_and_acted_on_no_more() -> None:
    async def scenario(hold: Hold) -> None:
        await lose_relays_after_event_6(hold)
        acted = len(hold.kind.acted)
        later = [event(seq) for seq in (7, 8, 9)]
        handle, attach = await reopened(hold, replace(ATTACH, acknowledged="life/8"), *later)
        assert attach["acknowledged"] == "life/8"
        assert [await read(handle) for _ in later] == [ack(7), ack(8), ack(9)]
        assert hold.kind.acted[acted:] == [event(9)]

    run(scenario)


@pytest.mark.parametrize("logged", ["life/5", "other/9", None])
def test_what_this_side_acted_on_past_the_logs_word_is_acknowledged(logged: str | None) -> None:
    async def scenario(hold: Hold) -> None:
        await lose_relays_after_event_6(hold)
        _, attach = await reopened(hold, replace(ATTACH, acknowledged=logged))
        assert attach["acknowledged"] == "life/6"

    run(scenario)


def test_a_turn_and_an_ask_whose_frames_this_side_answers_are_not_answered_by_the_attach() -> None:
    async def scenario(hold: Hold) -> None:
        await lose_relays_after_event_6(hold, EngineTurnFrame(seq=7, kind="timer"), call(8))
        logged = AttachFrame(
            acknowledged="life/8",
            turn=OpenTurn(turn=2, frame_id="life/7"),
            asks=[RaisedAsk(frame_id="life/8", ask_id="ask-8"), RaisedAsk(frame_id="life/3", ask_id="ask-3")],
            held=[],
        )
        _, attach = await reopened(hold, logged)
        assert (attach["turn"], attach["asks"]) == (None, [{"frame_id": "life/3", "ask_id": "ask-3"}])
        assert attach["held"] == ["life/7", "life/8"]

    run(scenario)


def test_an_answer_given_between_two_relays_goes_first_on_the_next() -> None:
    async def scenario(hold: Hold) -> None:
        first = await hold.opened(call(5), RelayEndFrame())
        await until(lambda: hold.kind.acted)
        first.exit(0)
        second, attach = await joined(hold)
        assert attach["held"] == ["life/5"]
        await hold.delivery.answer("life/5", CallResultFrame(call_id="c5", ok=True, result=1))
        await hold.delivery.post(InterruptFrame(id="1", turn=1))
        assert second.written.empty()
        send(second, hello("life/5"))
        assert [(await read(second))["type"] for _ in range(2)] == ["call_result", "interrupt"]

    run(scenario)


def test_an_answer_given_before_its_act_failed_goes_on_the_next_relay() -> None:
    async def scenario(hold: Hold) -> None:
        hold.kind.hold.clear()
        hold.kind.act_error = RuntimeError("the log refused it")
        first = await hold.opened(call(5))
        await until(lambda: hold.kind.acted)
        first.exit(0)
        await hold.delivery.answer("life/5", CallResultFrame(call_id="c5", ok=True, result=1))
        hold.kind.hold.set()
        await hold.wait_closed()
        assert hold.kind.ends == [("act_failed", "the log refused it")]
        opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
        second = await hold.relay(hello("life/5"))
        await opening
        assert (await read(second))["type"] == "call_result"

    run(scenario)


def test_a_relay_that_carries_figures_alone_is_not_started_for_ever() -> None:
    async def scenario(hold: Hold) -> None:
        figures = FiguresFrame(seq=1, turn=1, input_tokens=1, output_tokens=1, cost_usd=None)
        (await hold.opened(figures, RelayEndFrame())).exit(0)
        await hold.wait_closed()
        assert hold.kind.ends == [("engine_protocol", NO_FRAME_FITS)]
        assert hold.sandbox.started.empty()

    run(scenario)
