"""A bridge call's task without a store: a cancel nobody of the hold ordered, each callback handed to the bridge
raising, an end met while the call writes its own, a dispatch that returns after its call was stopped, and a call
whose tool waited for a person's answer, made once at every retry choice."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.agent_kinds import AskAnswered, AskExpired, AskOutcome, AskWithdrawn, BridgeCallResult
from tai42_contract.interactions import AskAnswer
from tai42_contract.monitoring import TokenUsage
from tai42_contract.ownership import RecordFrame
from tai42_contract.retry import RetryLevel
from tai42_contract.sessions import AGENT_TEMPLATE_KIND
from tai42_contract.tools import report_dispatch_usage
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.runs.connections_used import note_connection_used
from tai42_skeleton.runs.nested_calls import open_nested_calls
from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.actor import asks
from tai42_skeleton.sessions.actor import bridge as bridge_module
from tai42_skeleton.sessions.actor.bridge import ActingTurn, InFlightCall, SessionBridge, end_call
from tai42_skeleton.sessions.actor.held import TurnBind
from tai42_skeleton.tools.retry import dispatch_with_retry
from tai42_skeleton.tools.stage_frames import current_record_frames

from .._textless_errors import textless_errors
from .conftest import call_held_between, no_asker, resolved_connection


class _Log:
    """The bridge's writers: the events it wrote, the ``calls`` entries its ends wrote and each task its door saw
    end."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.entries: list[dict[str, Any]] = []
        self.children: list[asyncio.Task[Any]] = []

    async def logged_result(self, call_id: str) -> BridgeCallResult | None:
        return None

    async def write_event(self, event: str, data: dict[str, Any]) -> None:
        self.events.append(event)

    async def write_end(self, data: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        self.events.append("bridge.result")
        self.entries.extend(entries)

    def child_ended(self, task: asyncio.Task[Any]) -> None:
        self.children.append(task)


@pytest.fixture
def log() -> _Log:
    return _Log()


def _bridge(log: _Log, acting: ActingTurn) -> SessionBridge:
    return SessionBridge(
        acting, asker=no_asker, logged_result=log.logged_result, write_event=log.write_event, write_end=log.write_end
    )


async def _in_its_dispatch(in_flight: dict[str, InFlightCall], call_id: str) -> InFlightCall:
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while (call := in_flight.get(call_id)) is None or call.stage != "dispatching":
            await asyncio.sleep(0)
    return call


async def test_a_call_whose_task_is_cancelled_by_no_end_raises_the_cancel_to_its_caller_and_writes_no_end(
    log: _Log,
) -> None:
    forever = asyncio.Event()

    async def bind() -> TurnBind:
        await park_until(forever)
        raise AssertionError("the bind was released")

    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    calling = asyncio.create_task(_bridge(log, acting).call("c-1", "notes", {}))
    call = await _in_its_dispatch(acting.in_flight, "c-1")
    call.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    assert call.task.cancelled()
    assert log.events == ["bridge.call"]
    assert log.entries == []
    assert acting.in_flight == {}


async def test_a_call_whose_stopped_read_raises_lets_the_raise_out_and_starts_nothing(log: _Log) -> None:
    def stopped() -> bool:
        raise RuntimeError("the turn cannot be read")

    async def bind() -> TurnBind:
        raise AssertionError("the call was dispatched")

    acting = ActingTurn(
        session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended, stopped=stopped
    )
    with pytest.raises(RuntimeError, match="the turn cannot be read"):
        await _bridge(log, acting).call("c-1", "notes", {})
    assert acting.in_flight == {}
    assert log.events == []
    assert log.children == []


async def _bound_reaching_nothing() -> TurnBind:
    return TurnBind(door="api:sessions", identity=None, reach=[], retry=RetryLevel.NEVER_REACHED)


async def test_a_call_whose_child_door_raises_still_answers_its_caller_and_the_raise_reaches_the_loop(
    log: _Log,
) -> None:
    def door_raises(task: asyncio.Task[Any]) -> None:
        raise RuntimeError("the door broke")

    loop = asyncio.get_running_loop()
    handled: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: handled.append(context))
    try:
        acting = ActingTurn(
            session_id="s", number=1, run_id="r", template="t", bind=_bound_reaching_nothing, child_ended=door_raises
        )
        result = await _bridge(log, acting).call("c-1", "notes", {})
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    assert (result.ok, result.error) == (False, "tool notes is not in the session's reach")
    assert log.events == ["bridge.call", "bridge.result"]
    assert [entry["error"] for entry in log.entries] == ["tool notes is not in the session's reach"]
    (context,) = handled
    assert str(context["exception"]) == "the door broke"
    assert context["message"].startswith("Exception in callback")


async def test_a_call_whose_log_read_raises_fails_its_task_and_writes_nothing(log: _Log) -> None:
    failure = RuntimeError("the log cannot be read")

    async def logged_result(call_id: str) -> BridgeCallResult | None:
        raise failure

    async def bind() -> TurnBind:
        raise AssertionError("the call was dispatched")

    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    bridge = SessionBridge(
        acting, asker=no_asker, logged_result=logged_result, write_event=log.write_event, write_end=log.write_end
    )
    with pytest.raises(RuntimeError, match="the log cannot be read"):
        await bridge.call("c-1", "notes", {})
    assert log.events == []
    assert log.entries == []
    assert acting.in_flight == {}
    (child,) = log.children
    assert child.exception() is failure


async def test_a_call_whose_bind_raises_fails_its_task_after_its_bridge_call_and_writes_no_end(log: _Log) -> None:
    failure = RuntimeError("the identity store is unreachable")

    async def bind() -> TurnBind:
        raise failure

    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    with pytest.raises(RuntimeError, match="the identity store is unreachable"):
        await _bridge(log, acting).call("c-1", "notes", {})
    assert log.events == ["bridge.call"]
    assert log.entries == []
    assert acting.in_flight == {}
    (child,) = log.children
    assert child.exception() is failure


async def test_a_call_whose_turn_can_no_longer_be_bound_is_answered_that_error_and_ends(log: _Log) -> None:
    unbound = "the api door's identity cannot be bound: its key is disabled"

    async def bind() -> TurnBind:
        raise ActRefusedError(unbound)

    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    result = await _bridge(log, acting).call("c-1", "notes", {})
    assert (result.ok, result.error) == (False, unbound)
    assert log.events == ["bridge.call", "bridge.result"]
    assert [entry["error"] for entry in log.entries] == [unbound]
    (child,) = log.children
    assert child.exception() is None


@textless_errors
async def test_a_tool_s_error_whose_text_cannot_be_read_is_answered_by_its_type(
    log: _Log, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    class _Tools:
        async def run_tool(self, tool: str, arguments: dict[str, Any], *, retry: Any = None) -> str:
            raise error

    async def bind() -> TurnBind:
        return TurnBind(
            door="api:sessions", identity=DEPLOYMENT_IDENTITY, reach=["notes"], retry=RetryLevel.NEVER_REACHED
        )

    monkeypatch.setattr(bridge_module, "tai42_app", SimpleNamespace(tools=_Tools()))
    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    result = await _bridge(log, acting).call("c-1", "notes", {})
    assert (result.ok, result.error) == (False, type(error).__name__)
    assert log.events == ["bridge.call", "bridge.result"]


async def test_an_end_met_while_a_call_writes_its_own_end_changes_nothing(log: _Log) -> None:
    ending, written = asyncio.Event(), asyncio.Event()
    write_end = call_held_between(ending, written, log.write_end)
    acting = ActingTurn(
        session_id="s", number=1, run_id="r", template="t", bind=_bound_reaching_nothing, child_ended=log.child_ended
    )
    bridge = SessionBridge(
        acting, asker=no_asker, logged_result=log.logged_result, write_event=log.write_event, write_end=write_end
    )
    calling = asyncio.create_task(bridge.call("c-1", "notes", {}))
    await asyncio.wait_for(ending.wait(), WAIT_TIMEOUT_S)
    call = acting.in_flight["c-1"]
    end_call(call, "stopped")
    assert call.ended_with is None
    assert call.task.cancelling() == 0
    written.set()
    result = await calling
    assert (result.ok, result.error) == (False, "tool notes is not in the session's reach")
    assert log.events == ["bridge.call", "bridge.result"]
    assert [entry["error"] for entry in log.entries] == ["tool notes is not in the session's reach"]


async def test_a_call_whose_end_write_raises_fails_its_task_with_the_raise_and_writes_none_of_its_end(
    log: _Log,
) -> None:
    failure = RuntimeError("the run index refused the entry")
    ended: list[dict[str, Any]] = []

    async def write_end(data: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        # The one write of the end rolls back whole: its bridge.result is not of record.
        ended.append(data)
        raise failure

    acting = ActingTurn(
        session_id="s", number=1, run_id="r", template="t", bind=_bound_reaching_nothing, child_ended=log.child_ended
    )
    bridge = SessionBridge(
        acting, asker=no_asker, logged_result=log.logged_result, write_event=log.write_event, write_end=write_end
    )
    with pytest.raises(RuntimeError, match="the run index refused the entry"):
        await bridge.call("c-1", "notes", {})
    assert [data["error"] for data in ended] == ["tool notes is not in the session's reach"]
    assert log.events == ["bridge.call"]
    assert log.entries == []
    assert acting.in_flight == {}
    (child,) = log.children
    assert child.exception() is failure


async def test_a_dispatch_that_returns_after_its_call_was_stopped_ends_it_stopped_with_what_it_collected(
    log: _Log, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted, stopped = asyncio.Event(), asyncio.Event()

    class _Tools:
        async def run_tool(self, tool: str, arguments: dict[str, Any], *, retry: Any = None) -> str:
            note_connection_used(resolved_connection(shared=False))
            report_dispatch_usage(TokenUsage(input_tokens=10, output_tokens=5, cost_usd=0.25))
            noted.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # A tool that takes the cancel back and answers: its answer comes after the stop.
                stopped.set()
            return "late"

    async def bind() -> TurnBind:
        return TurnBind(
            door="api:sessions", identity=DEPLOYMENT_IDENTITY, reach=["notes"], retry=RetryLevel.NEVER_REACHED
        )

    monkeypatch.setattr(bridge_module, "tai42_app", SimpleNamespace(tools=_Tools()))
    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    calling = asyncio.create_task(_bridge(log, acting).call("c-1", "notes", {}))
    await asyncio.wait_for(noted.wait(), WAIT_TIMEOUT_S)
    end_call(acting.in_flight["c-1"], "stopped")
    result = await calling
    assert stopped.is_set()
    assert (result.ok, result.error, result.cost_usd) == (False, "call c-1 was stopped", 0.25)
    assert log.events == ["bridge.call", "bridge.result"]
    (entry,) = log.entries
    assert (entry["error"], entry["attempts"], entry["cost_usd"]) == ("call c-1 was stopped", [], 0.25)
    assert entry["connection"] == {"connection_id": "conn-1", "shared": False}


async def test_a_call_whose_costs_add_up_past_a_float_s_range_is_answered_with_no_cost(
    log: _Log, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Tools:
        async def run_tool(self, tool: str, arguments: dict[str, Any], *, retry: Any = None) -> str:
            report_dispatch_usage(TokenUsage(input_tokens=2, cost_usd=1e308))
            report_dispatch_usage(TokenUsage(input_tokens=2, cost_usd=1e308))
            return "answered"

    async def bind() -> TurnBind:
        return TurnBind(
            door="api:sessions", identity=DEPLOYMENT_IDENTITY, reach=["notes"], retry=RetryLevel.NEVER_REACHED
        )

    monkeypatch.setattr(bridge_module, "tai42_app", SimpleNamespace(tools=_Tools()))
    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    result = await _bridge(log, acting).call("c-1", "notes", {})
    assert (result.ok, result.result, result.cost_usd) == (True, "answered", None)
    assert log.events == ["bridge.call", "bridge.result"]
    (entry,) = log.entries
    assert (entry["ok"], entry["cost_usd"]) == (True, None)


async def test_a_call_stopped_after_its_tool_s_own_call_ended_is_written_with_that_call(
    log: _Log, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = asyncio.Event()
    nested = {"call_id": None, "name": "inner", "ok": True}

    class _Tools:
        async def run_tool(self, tool: str, arguments: dict[str, Any], *, retry: Any = None) -> str:
            entries = open_nested_calls()
            assert entries is not None
            entries.append(nested)
            called.set()
            await asyncio.Event().wait()
            return "never"

    async def bind() -> TurnBind:
        return TurnBind(
            door="api:sessions", identity=DEPLOYMENT_IDENTITY, reach=["notes"], retry=RetryLevel.NEVER_REACHED
        )

    monkeypatch.setattr(bridge_module, "tai42_app", SimpleNamespace(tools=_Tools()))
    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    calling = asyncio.create_task(_bridge(log, acting).call("c-1", "notes", {}))
    await asyncio.wait_for(called.wait(), WAIT_TIMEOUT_S)
    end_call(acting.in_flight["c-1"], "stopped")
    await calling
    first, own = log.entries
    assert first == nested
    assert (own["call_id"], own["error"]) == ("c-1", "call c-1 was stopped")


async def test_a_call_runs_under_the_record_of_its_session_s_template(
    log: _Log, monkeypatch: pytest.MonkeyPatch
) -> None:
    under: list[tuple[RecordFrame, ...]] = []

    class _Tools:
        async def run_tool(self, tool: str, arguments: dict[str, Any], *, retry: Any = None) -> str:
            under.append(current_record_frames())
            return "answered"

    async def bind() -> TurnBind:
        return TurnBind(
            door="api:sessions", identity=DEPLOYMENT_IDENTITY, reach=["notes"], retry=RetryLevel.NEVER_REACHED
        )

    monkeypatch.setattr(bridge_module, "tai42_app", SimpleNamespace(tools=_Tools()))
    acting = ActingTurn(session_id="s", number=1, run_id="r", template="helper", bind=bind, child_ended=log.child_ended)
    await _bridge(log, acting).call("c-1", "notes", {})
    assert under == [(RecordFrame(kind=AGENT_TEMPLATE_KIND.key, name="helper"),)]


@pytest.mark.parametrize("level", list(RetryLevel))
async def test_a_turn_s_tool_call_runs_at_its_agent_s_retry_choice(
    log: _Log, monkeypatch: pytest.MonkeyPatch, level: RetryLevel
) -> None:
    given: list[Any] = []

    class _Tools:
        async def run_tool(self, tool: str, arguments: dict[str, Any], *, retry: Any = None) -> str:
            given.append(retry)
            return "answered"

    async def bind() -> TurnBind:
        return TurnBind(door="api:sessions", identity=DEPLOYMENT_IDENTITY, reach=["notes"], retry=level)

    monkeypatch.setattr(bridge_module, "tai42_app", SimpleNamespace(tools=_Tools()))
    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    assert (await _bridge(log, acting).call("c-1", "notes", {})).ok
    assert given == [level]


@pytest.mark.parametrize(
    "outcome",
    [
        AskAnswered(answer=AskAnswer(answer="yes", reply_to=None, params=None)),
        AskWithdrawn(cause="cancelled"),
        AskExpired(),
    ],
    ids=["answered", "cancelled", "expired"],
)
@pytest.mark.parametrize("level", list(RetryLevel), ids=str)
async def test_a_call_whose_tool_waited_for_a_person_s_answer_and_failed_is_made_once(
    log: _Log, monkeypatch: pytest.MonkeyPatch, outcome: AskOutcome, level: RetryLevel
) -> None:
    raised: list[str] = []

    async def raise_ask(*_args: Any, **_kwargs: Any) -> asks.RaisedAsk:
        raised.append("go on?")
        waiter: asyncio.Future[AskOutcome] = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(waiter.set_result, outcome)
        return asks.RaisedAsk(ask_id="a-1", budget=60, waiter=waiter)

    async def asks_then_fails() -> None:
        await ask("go on?")
        raise TimeoutError("no answer from the service")

    class _Tools:
        async def run_tool(self, tool: str, arguments: dict[str, Any], *, retry: RetryLevel) -> Any:
            return await dispatch_with_retry(tool, retry, asks_then_fails)

    async def bind() -> TurnBind:
        return TurnBind(door="api:sessions", identity=DEPLOYMENT_IDENTITY, reach=["notes"], retry=level)

    held = SimpleNamespace(session_id="s", record=SimpleNamespace(owner="usr-alice"), ask_waiters={})

    def asker(call_id: str) -> asks.CallAsker:
        return asks.CallAsker(holder=cast(Any, SimpleNamespace(held=held)), turn=1, work_id=None, call_id=call_id)

    monkeypatch.setattr(asks, "raise_session_ask", raise_ask)
    monkeypatch.setattr(bridge_module, "tai42_app", SimpleNamespace(tools=_Tools()))
    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=log.child_ended)
    bridge = SessionBridge(
        acting, asker=asker, logged_result=log.logged_result, write_event=log.write_event, write_end=log.write_end
    )
    result = await bridge.call("c-1", "notes", {})
    assert (result.ok, raised) == (False, ["go on?"])
