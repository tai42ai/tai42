"""The engine's requests: whose runtime each is acted on through, and each way it is answered."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    BridgeCallResult,
    EngineOrigin,
    HoldEnded,
    RuntimeRefused,
    SessionRuntime,
    TurnRuntime,
)
from tai42_contract.interactions.models.formats import AnswerFormat
from tai42_contract.secrets import SECRET_MARK

from tai42_agents.claude_code.engine.protocol import AskFrame, CallFrame, DescribeFrame, ToolPermission, UpFrame
from tai42_agents.claude_code.kind.delivery import Delivery, DeliveryActs, HoldDroppedError
from tai42_agents.claude_code.kind.engine_requests import EngineRequests
from tai42_agents.claude_code.kind.relay import RelaySettings

from ._kind_engine import HELLO, NOTHING_LOGGED, TOOL, read, send
from ._session_runtime_fake import (
    SESSION_HOME,
    BridgeCall,
    FakeExecHandle,
    FakeSessionRuntime,
    FakeTurnRuntime,
    FakeWorkRuntime,
    HeldBridge,
    RaisedAsk,
)
from ._waits import DEADLINE_SECONDS, let_run, until
from .conftest import APP

SETTINGS = RelaySettings(frame_max_bytes=10_000, exec_output_bytes=50_000, exec_timeout_seconds=60)
SCHEMA = {"type": "object", "properties": {"decision": {"type": "string"}}}


class HeldWork(FakeWorkRuntime):
    """A work whose asks return their id once ``release`` is set, or raise ``refusal``."""

    def __init__(self, work_id: str) -> None:
        super().__init__(work_id)
        self.release = asyncio.Event()
        self.refusal: Exception | None = None

    async def ask(self, *args: Any, **kwargs: Any) -> str:
        if self.refusal is not None:
            raise self.refusal
        ask_id = await super().ask(*args, **kwargs)
        await self.release.wait()
        return ask_id


class Hold:
    """One hold whose engine the test plays, turn 1 the input's and turn 2 the engine's own."""

    def __init__(self) -> None:
        self.runtime = FakeSessionRuntime(tools=[TOOL])
        self.engine_turn = FakeTurnRuntime(2, EngineOrigin(kind="timer"), "life/1")
        self.delivery = Delivery(
            self.runtime,
            DeliveryActs(
                act=self._act,
                fail=self._never,
                engine_gone=self._never,
                relays_failed=self._never,
                relay_killed=self._never,
                act_failed=self._act_failed,
            ),
        )
        self.failed: list[BaseException] = []
        self.requests = EngineRequests(
            self.delivery, runtime_of_turn=self._runtime_of_turn, runtime_of_work=lambda rt, work_id: rt.work(work_id)
        )
        self.handle: FakeExecHandle

    async def _never(self, runtime: SessionRuntime, *cause: object) -> Any:
        raise AssertionError(cause)

    async def _act(self, runtime: SessionRuntime, frame: Any, frame_id: str) -> None:
        self.requests.start(runtime, frame, frame_id)

    async def _act_failed(self, runtime: SessionRuntime, error: BaseException) -> None:
        self.failed.append(error)

    def _runtime_of_turn(self, runtime: SessionRuntime, turn: int) -> SessionRuntime | TurnRuntime | None:
        if turn == 1:
            return runtime
        if turn == 2:
            return self.engine_turn
        return None

    async def open(self) -> None:
        opening = asyncio.create_task(self.delivery.open(NOTHING_LOGGED, SETTINGS, home=SESSION_HOME))
        self.handle = await asyncio.wait_for(self.runtime.sandbox.started.get(), DEADLINE_SECONDS)
        await self.answer()
        self.send(HELLO)
        await opening

    def send(self, *frames: UpFrame) -> None:
        send(self.handle, *frames)

    async def answer(self) -> dict[str, Any]:
        """The next frame the holder wrote."""
        return await read(self.handle)

    async def answer_to(self, frame: UpFrame) -> dict[str, Any]:
        self.send(frame)
        return await self.answer()


def run(scenario: Callable[[Hold], Coroutine[Any, Any, None]]) -> None:
    async def main() -> None:
        hold = Hold()
        try:
            await hold.open()
            await scenario(hold)
        finally:
            await hold.delivery.close()

    asyncio.run(main())


def call(seq: int, **members: Any) -> CallFrame:
    fields = {"turn": 1, "call_id": f"c{seq}", "name": "relay_send", "arguments": {"a": 1}} | members
    return CallFrame(seq=seq, **fields)


def ask(seq: int, **members: Any) -> AskFrame:
    return AskFrame(seq=seq, **({"turn": 1, "question": "Go on?", "answer_format": "text"} | members))


def call_error(seq: int, error: str) -> dict[str, Any]:
    return {"type": "call_result", "call_id": f"c{seq}", "ok": False, "error": error}


# --- Whose act it is ------------------------------------------------------------------------


def test_a_call_runs_on_the_bridge_of_its_turn_or_of_its_work() -> None:
    async def scenario(hold: Hold) -> None:
        # A work outlives its turn, whose number its frames still carry.
        work = hold.runtime.works["w"] = FakeWorkRuntime("w")
        bridges = [hold.runtime.bridge, hold.engine_turn.bridge, work.bridge]
        for number, bridge in enumerate(bridges):
            bridge.on_call = lambda _, number=number: BridgeCallResult(ok=True, result={"bridge": number})
        frames = [call(1), call(2, turn=2), call(3, turn=7, work_id="w")]
        for number, frame in enumerate(frames):
            assert await hold.answer_to(frame) == {
                "type": "call_result",
                "call_id": frame.call_id,
                "ok": True,
                "result": {"bridge": number},
            }
            assert bridges[number].calls == [BridgeCall(frame.call_id, "relay_send", {"a": 1})]

    run(scenario)


def test_an_ask_is_raised_by_its_turn_or_by_its_work_under_its_frames_id() -> None:
    async def scenario(hold: Hold) -> None:
        work = hold.runtime.works["w"] = FakeWorkRuntime("w")
        answers = [
            await hold.answer_to(ask(1, answer_format="form", schema=SCHEMA)),
            await hold.answer_to(ask(2, turn=2, answer_format="select", options=["yes", "no"])),
            await hold.answer_to(ask(3, turn=7, work_id="w")),
        ]
        assert answers == [
            {"type": "ask_raised", "seq": 1, "ask_id": "session-ask-1"},
            {"type": "ask_raised", "seq": 2, "ask_id": "turn-2-ask-1"},
            {"type": "ask_raised", "seq": 3, "ask_id": "w-ask-1"},
        ]
        assert [*hold.runtime.asks, *hold.engine_turn.asks, *work.asks] == [
            RaisedAsk("session-ask-1", "Go on?", AnswerFormat.FORM, None, SCHEMA, None, "resume", "life/1"),
            RaisedAsk("turn-2-ask-1", "Go on?", AnswerFormat.SELECT, ["yes", "no"], None, None, "resume", "life/2"),
            RaisedAsk("w-ask-1", "Go on?", AnswerFormat.TEXT, None, None, None, "resume", "life/3"),
        ]

    run(scenario)


def test_a_permission_ask_is_raised_with_the_platforms_text_of_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    marked = {"type": "object", "properties": {"key": {"type": "string", **SECRET_MARK}}}
    monkeypatch.setitem(APP.tools.held, "store", marked)
    permission = ToolPermission(
        tool_name="mcp__tai42__store", platform_tool="store", tool_input={"key": "k"}, reason=None, blocked_path=None
    )

    async def scenario(hold: Hold) -> None:
        answer = await hold.answer_to(ask(1, question=permission, answer_format="form", schema=SCHEMA))
        assert answer == {"type": "ask_raised", "seq": 1, "ask_id": "session-ask-1"}
        question = 'mcp__tai42__store\n{\n  "key": "[secret]"\n}'
        assert hold.runtime.asks == [
            RaisedAsk("session-ask-1", question, AnswerFormat.FORM, None, SCHEMA, None, "resume", "life/1")
        ]

    run(scenario)


def test_a_describe_is_answered_with_the_running_turns_definition() -> None:
    async def scenario(hold: Hold) -> None:
        assert await hold.answer_to(DescribeFrame(seq=1, name="relay_send")) == {
            "type": "describe_result",
            "name": "relay_send",
            "definition": {"name": "relay_send", "description": "Send an event", "schema": {"type": "object"}},
        }

    run(scenario)


def test_a_request_acts_for_its_work_as_it_stands_when_the_frame_is_read() -> None:
    async def scenario(hold: Hold) -> None:
        work = hold.runtime.works["w"] = FakeWorkRuntime("w")
        hold.requests.start(hold.runtime, call(1, work_id="w"), "life/1")
        del hold.runtime.works["w"]
        assert len(work.bridge.calls) == 1

    run(scenario)


# --- What the platform refuses or fails on --------------------------------------------------


def test_a_request_of_a_turn_or_a_work_that_ended_is_answered_with_the_refusal() -> None:
    async def scenario(hold: Hold) -> None:
        assert await hold.answer_to(call(1, turn=3)) == call_error(1, "turn 3 ended")
        assert await hold.answer_to(call(2, work_id="w")) == call_error(2, "work w is not open")
        refused = {"type": "ask_raised", "seq": 3, "error": "turn 3 ended"}
        assert await hold.answer_to(ask(3, turn=3)) == refused
        refused = {"type": "ask_raised", "seq": 4, "error": "work w is not open"}
        assert await hold.answer_to(ask(4, work_id="w")) == refused
        assert hold.runtime.bridge.calls == []
        assert hold.runtime.asks == []

    run(scenario)


def test_what_the_platform_refuses_is_the_requests_answer() -> None:
    def refused(_: BridgeCall) -> BridgeCallResult:
        raise RuntimeRefused("a turn is running")

    async def scenario(hold: Hold) -> None:
        work = hold.runtime.works["w"] = HeldWork("w")
        work.refusal = RuntimeRefused("the form has no title")
        hold.runtime.bridge.on_call = refused
        assert await hold.answer_to(call(1)) == call_error(1, "a turn is running")
        refused_ask = {"type": "ask_raised", "seq": 2, "error": "the form has no title"}
        assert await hold.answer_to(ask(2, work_id="w")) == refused_ask
        assert await hold.answer_to(DescribeFrame(seq=3, name="other")) == {
            "type": "describe_result",
            "name": "other",
            "error": "tool other is not in the session's reach",
        }
        assert hold.failed == []

    run(scenario)


def broken_call(_: BridgeCall) -> BridgeCallResult:
    raise RuntimeError("the bridge broke")


@pytest.mark.parametrize(
    ("frame", "failure"),
    [(call(1), "the bridge broke"), (ask(1, answer_format="riddle"), "'riddle' is not a valid AnswerFormat")],
    ids=["call", "ask"],
)
def test_a_request_whose_act_fails_on_no_refusal_ends_the_relays_as_an_act_that_failed(
    frame: UpFrame, failure: str
) -> None:
    async def scenario(hold: Hold) -> None:
        hold.runtime.bridge.on_call = broken_call
        hold.send(frame)
        await until(lambda: hold.failed)
        assert [str(error) for error in hold.failed] == [failure]
        assert hold.handle.killed
        assert hold.handle.written.empty()

    run(scenario)


def test_a_request_whose_act_the_holds_end_cuts_is_answered_nothing() -> None:
    def cut(_: BridgeCall) -> BridgeCallResult:
        raise HoldEnded("the hold ended")

    async def scenario(hold: Hold) -> None:
        hold.runtime.bridge.on_call = cut
        hold.send(call(1))
        end = await asyncio.wait_for(hold.delivery.wait_end(), DEADLINE_SECONDS)
        assert isinstance(end, HoldDroppedError)
        assert str(end) == "the hold ended"
        assert hold.failed == []
        assert hold.handle.written.empty()

    run(scenario)


@pytest.mark.parametrize(
    ("error", "told"),
    [("call c1 was stopped", "call c1 was stopped"), (None, "the platform gave no cause")],
)
def test_a_call_that_failed_is_answered_with_its_error(error: str | None, told: str) -> None:
    async def scenario(hold: Hold) -> None:
        hold.runtime.bridge.on_call = lambda _: BridgeCallResult(ok=False, error=error)
        assert await hold.answer_to(call(1)) == call_error(1, told)

    run(scenario)


def test_a_result_json_has_no_form_for_is_answered_as_an_error() -> None:
    async def scenario(hold: Hold) -> None:
        hold.runtime.bridge.on_call = lambda _: BridgeCallResult(ok=True, result=float("nan"))
        assert await hold.answer_to(call(1)) == call_error(1, "Out of range float values are not JSON compliant: nan")

    run(scenario)


# --- Beside the reading, and what a member waits for ----------------------------------------


def test_the_calls_of_a_turn_are_waited_for_and_those_of_its_works_are_not() -> None:
    async def scenario(hold: Hold) -> None:
        own, works = HeldBridge(), HeldBridge()
        hold.engine_turn._bridge = own
        work = hold.runtime.works["w"] = FakeWorkRuntime("w")
        work._bridge = works
        hold.send(call(1, turn=2), call(2, turn=2, work_id="w"), call(3))
        # The last one is read and answered while the first two run.
        assert (await hold.answer())["call_id"] == "c3"
        await asyncio.wait_for(hold.requests.wait_turn_calls_answered(1), DEADLINE_SECONDS)
        waiting = asyncio.create_task(hold.requests.wait_turn_calls_answered(2))
        await let_run(20)
        assert not waiting.done()
        own.release.set()
        await asyncio.wait_for(waiting, DEADLINE_SECONDS)
        assert (await hold.answer())["call_id"] == "c1"
        assert hold.handle.written.empty()
        works.release.set()
        assert (await hold.answer())["call_id"] == "c2"

    run(scenario)


def test_the_calls_of_a_turn_that_ended_are_answered_ended_and_waited_for_no_more_while_a_works_go_on() -> None:
    async def scenario(hold: Hold) -> None:
        own, works = HeldBridge(), HeldBridge()
        hold.engine_turn._bridge = own
        work = hold.runtime.works["w"] = FakeWorkRuntime("w")
        work._bridge = works
        hold.send(call(1, turn=2), call(2, turn=2, work_id="w"))
        await until(lambda: own.calls and works.calls)
        await hold.requests.end_turn_calls(2)
        assert await hold.answer() == call_error(1, "turn 2 ended")
        await asyncio.wait_for(hold.requests.wait_turn_calls_answered(2), DEADLINE_SECONDS)
        own.release.set()
        await let_run(20)
        assert hold.handle.written.empty()
        works.release.set()
        assert (await hold.answer())["call_id"] == "c2"
        assert hold.failed == []

    run(scenario)


def test_the_asks_being_raised_are_waited_for_until_the_engine_has_their_ids() -> None:
    async def scenario(hold: Hold) -> None:
        work = hold.runtime.works["w"] = HeldWork("w")
        hold.send(ask(1, work_id="w"))
        await let_run(20)
        waiting = asyncio.create_task(hold.requests.wait_asks_answered())
        await let_run(20)
        assert (len(work.asks), waiting.done()) == (1, False)
        work.release.set()
        await asyncio.wait_for(waiting, DEADLINE_SECONDS)
        assert await hold.answer() == {"type": "ask_raised", "seq": 1, "ask_id": "w-ask-1"}
        await asyncio.wait_for(hold.requests.wait_asks_answered(), DEADLINE_SECONDS)

    run(scenario)
