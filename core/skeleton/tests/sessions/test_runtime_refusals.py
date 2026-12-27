"""Every refusal of a kind's call on its runtime raises one of the contract's two: ``HoldEnded`` or ``RuntimeRefused``.

The runtimes and the bridges they hand translate each ``ActRefusedError`` beneath any member into the contract's
class, ``HoldEnded`` for an act left to the next holder and ``RuntimeRefused`` for any other, its text the refusal's
and the refusal its cause; any other raise reaches the kind unchanged.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    AcknowledgedTurn,
    BridgeCallResult,
    BridgeTool,
    BridgeToolDefinition,
    HoldEnded,
    KindEvent,
    RuntimeRefused,
    ToolBridge,
)
from tai42_contract.interactions.models.formats import AnswerFormat

from tai42_skeleton.sessions.act_refusals import ActRefusedError, LeftToNextHolderError
from tai42_skeleton.sessions.actor import opening
from tai42_skeleton.sessions.actor.engine_gone import REPORTED_DURING_START
from tai42_skeleton.sessions.actor.held import Hold, HoldEndedError
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.runtime import HolderRuntime
from tai42_skeleton.sessions.writes import LeaseLostError

from .conftest import ENGINE_ORIGIN, held_session, running_turn

#: The refusal of every act through a hold that has ended.
_ENDED = HoldEndedError("s-1")


class _NoWorkOpen:
    """The holder's acts of a session with no open work."""

    def work_is_open(self, work_id: str) -> bool:
        return False


def _runtime() -> HolderRuntime:
    return HolderRuntime(held_session(Hold("t-1")), cast(Any, _NoWorkOpen()))


def _ask_outside_a_turn() -> Awaitable[Any]:
    return _runtime().ask("which?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-1")


def _bridge_outside_a_turn() -> Awaitable[Any]:
    return _runtime().bridge.call("c-1", "a_tool", {})


async def _work_not_open() -> Any:
    return _runtime().work("w-1")


@pytest.mark.parametrize(
    ("act", "text"),
    [
        (_ask_outside_a_turn, "ask outside a turn names no open work"),
        (_bridge_outside_a_turn, "bridge outside a turn names no open work"),
        (_work_not_open, "work w-1 is not open"),
    ],
    ids=["ask", "bridge", "work"],
)
async def test_an_act_the_unbound_runtime_refuses_raises_the_contract_s_refusal(
    act: Callable[[], Awaitable[Any]], text: str
) -> None:
    with pytest.raises(RuntimeRefused, match=rf"^{text}$"):
        await act()


async def test_an_engine_s_end_reported_during_its_start_raises_the_contract_s_refusal() -> None:
    held = held_session(Hold("t-1"))
    held.engine_call = "start"
    with pytest.raises(RuntimeRefused, match=rf"^{REPORTED_DURING_START}$") as refused:
        await Holder(held, continued=True).runtime.engine_gone("the engine broke")
    assert isinstance(refused.value.__cause__, ActRefusedError)


class _RefusingBridge:
    """A bridge of the platform whose every member raises ``refusal``."""

    def __init__(self, refusal: Exception) -> None:
        self._refusal = refusal

    async def call(self, call_id: str, tool: str, arguments: Any) -> BridgeCallResult:
        raise self._refusal

    async def list(self) -> Sequence[BridgeTool]:
        raise self._refusal

    async def describe(self, name: str) -> BridgeToolDefinition:
        raise self._refusal

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        raise self._refusal


class _RefusingActs:
    """The holder's acts of a session with work ``w-1`` open and engine turn 1 running, each act raising ``refusal``.

    ``refused`` names the one read that raises it too, where one does; ``bridge`` is the bridge every act is handed;
    with ``opens``, ``open_engine_turn`` opens turn 1 instead of raising.
    """

    def __init__(
        self, refusal: Exception, *, refused: str | None = None, bridge: ToolBridge | None = None, opens: bool = False
    ) -> None:
        self._refusal = refusal
        self._refused = refused
        self._bridge = bridge if bridge is not None else _RefusingBridge(refusal)
        self._opens = opens

    def _read(self, name: str) -> None:
        if self._refused == name:
            raise self._refusal

    def bridge_for(self, *, work_id: str | None, turn: int | None) -> ToolBridge:
        self._read("bridge_for")
        return self._bridge

    async def emit_for_work(self, work_id: str, event: KindEvent) -> None:
        raise self._refusal

    async def emit_for_turn(self, turn: int, event: KindEvent) -> None:
        raise self._refusal

    async def end_engine_turn(self, turn: int, origin_kind: str | None) -> None:
        raise self._refusal

    async def open_engine_turn(self, origin: Any, frame_id: str) -> int:
        if self._opens:
            return 1
        raise self._refusal

    async def fail_from_kind(self, code: str, message: str) -> None:
        raise self._refusal

    async def report_engine_gone(self, message: str) -> None:
        raise self._refusal

    async def logged_acknowledgement(self) -> Acknowledged:
        raise self._refusal

    def work_is_open(self, work_id: str) -> bool:
        self._read("work_is_open")
        return True

    async def raise_kind_ask(self, site: Any, question: str, answer_format: str, **shape: Any) -> str:
        raise self._refusal

    def turn_is_running(self, turn: int) -> bool:
        self._read("turn_is_running")
        return True

    def work_turn(self, work_id: str) -> int:
        return 1


def _runtime_over(acts: _RefusingActs) -> HolderRuntime:
    """The unbound runtime of a held session whose turn 1 runs, over ``acts``."""
    held = held_session(Hold("t-1"))
    held.turn = running_turn(input_id=None, door="engine")
    return HolderRuntime(held, cast(Any, acts))


async def _turn(refusal: Exception, **acts: Any) -> Any:
    """The runtime bound to engine turn 1, over acts raising ``refusal``."""
    return await _runtime_over(_RefusingActs(refusal, opens=True, **acts)).open_turn(ENGINE_ORIGIN, "f-1")


def _work(refusal: Exception, **acts: Any) -> Any:
    """The runtime bound to work ``w-1``, over acts raising ``refusal``."""
    return _runtime_over(_RefusingActs(refusal, **acts)).work("w-1")


async def _ask(runtime: Any) -> Any:
    return await runtime.ask("which?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-1")


_EVENT = cast(KindEvent, SimpleNamespace(event="usage"))


async def _unbound_ask(refusal: Exception) -> Any:
    return await _ask(_runtime_over(_RefusingActs(refusal)))


async def _work_ask(refusal: Exception) -> Any:
    return await _ask(_work(refusal))


async def _turn_ask(refusal: Exception) -> Any:
    return await _ask(await _turn(refusal))


async def _open_turn(refusal: Exception) -> Any:
    return await _runtime_over(_RefusingActs(refusal)).open_turn(ENGINE_ORIGIN, "f-1")


async def _fail(refusal: Exception) -> Any:
    return await _runtime_over(_RefusingActs(refusal)).fail("engine_lost", "the engine broke")


async def _engine_gone(refusal: Exception) -> Any:
    return await _runtime_over(_RefusingActs(refusal)).engine_gone("the engine broke")


async def _acknowledged(refusal: Exception) -> Any:
    return await _runtime_over(_RefusingActs(refusal)).acknowledged()


async def _work_of_a_refused_read(refusal: Exception) -> Any:
    return _work(refusal, refused="work_is_open")


async def _work_emit(refusal: Exception) -> Any:
    return await _work(refusal).emit(_EVENT)


async def _turn_emit(refusal: Exception) -> Any:
    return await (await _turn(refusal)).emit(_EVENT)


async def _turn_end(refusal: Exception) -> Any:
    return await (await _turn(refusal)).end()


async def _turn_end_of_a_refused_read(refusal: Exception) -> Any:
    return await (await _turn(refusal, refused="turn_is_running")).end()


async def _bridge_of_a_refused_read(refusal: Exception) -> Any:
    return await _runtime_over(_RefusingActs(refusal, refused="bridge_for")).bridge.list()


#: Each member of a runtime a kind calls that acts through the holder, over acts raising the refusal it is handed.
_DOORS: dict[str, Callable[[Exception], Awaitable[Any]]] = {
    "ask": _unbound_ask,
    "work ask": _work_ask,
    "turn ask": _turn_ask,
    "work": _work_of_a_refused_read,
    "open_turn": _open_turn,
    "fail": _fail,
    "engine_gone": _engine_gone,
    "acknowledged": _acknowledged,
    "work emit": _work_emit,
    "turn emit": _turn_emit,
    "turn end": _turn_end,
    "turn end's read": _turn_end_of_a_refused_read,
    "bridge's read": _bridge_of_a_refused_read,
}


@pytest.mark.parametrize("door", list(_DOORS))
async def test_an_act_through_a_hold_that_has_ended_reaches_the_kind_as_the_contract_s_hold_end(door: str) -> None:
    with pytest.raises(HoldEnded, match=rf"^{_ENDED}$") as refused:
        await _DOORS[door](_ENDED)
    assert refused.value.__cause__ is _ENDED


async def test_the_kind_reads_what_the_log_holds_of_its_engine_s_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    logged = Acknowledged(frame_id="life/9", turn=AcknowledgedTurn(turn=4, frame_id="life/2"))

    async def of_session(session_id: str) -> Acknowledged:
        assert session_id == "s-1"
        return logged

    monkeypatch.setattr(opening, "logged_acknowledgement", of_session)
    assert await Holder(held_session(Hold("t-1"))).runtime.acknowledged() is logged


async def _unbound_bridge(refusal: Exception) -> ToolBridge:
    return _runtime_over(_RefusingActs(refusal)).bridge


async def _work_bridge(refusal: Exception) -> ToolBridge:
    return _work(refusal).bridge


async def _turn_bridge(refusal: Exception) -> ToolBridge:
    return (await _turn(refusal)).bridge


#: Each runtime's bridge, over acts raising the refusal it is handed.
_BRIDGES: dict[str, Callable[[Exception], Awaitable[ToolBridge]]] = {
    "unbound": _unbound_bridge,
    "work": _work_bridge,
    "turn": _turn_bridge,
}

#: Each member of a bridge, called.
_MEMBERS: dict[str, Callable[[ToolBridge], Awaitable[Any]]] = {
    "call": lambda bridge: bridge.call("c-1", "notes", {}),
    "list": lambda bridge: bridge.list(),
    "describe": lambda bridge: bridge.describe("notes"),
    "search": lambda bridge: bridge.search("notes"),
}


@pytest.mark.parametrize("member", list(_MEMBERS))
@pytest.mark.parametrize("runtime", list(_BRIDGES))
async def test_a_bridge_act_through_a_hold_that_has_ended_reaches_the_kind_as_the_contract_s_hold_end(
    runtime: str, member: str
) -> None:
    bridge = await _BRIDGES[runtime](_ENDED)
    with pytest.raises(HoldEnded, match=rf"^{_ENDED}$") as refused:
        await _MEMBERS[member](bridge)
    assert refused.value.__cause__ is _ENDED


@pytest.mark.parametrize(
    ("refusal", "contract_type"),
    [
        (_ENDED, HoldEnded),
        (LeaseLostError("s-1"), HoldEnded),
        (LeftToNextHolderError("engine turn fe1 was lost with its worker"), HoldEnded),
        (ActRefusedError("the engine door's identity cannot be bound: its key is disabled"), RuntimeRefused),
    ],
    ids=["hold ended", "lease lost", "left to the next holder", "an act's own refusal"],
)
async def test_each_platform_refusal_reaches_the_kind_as_its_contract_type_with_its_text(
    refusal: Exception, contract_type: type[Exception]
) -> None:
    with pytest.raises(contract_type) as refused:
        await _fail(refusal)
    assert type(refused.value) is contract_type
    assert str(refused.value) == str(refusal)
    assert refused.value.__cause__ is refusal


@pytest.mark.parametrize(
    "raised",
    [RuntimeError("the store broke"), LookupError("no such row")],
    ids=["runtime error", "lookup error"],
)
async def test_a_raise_that_is_no_refusal_reaches_the_kind_unchanged(raised: Exception) -> None:
    with pytest.raises(type(raised)) as escaped:
        await _fail(raised)
    assert escaped.value is raised


def test_a_sandbox_read_with_no_compute_up_is_refused_as_the_contracts_runtime_refused() -> None:
    with pytest.raises(RuntimeRefused, match=r"^session s-1 has no compute up$") as refused:
        _ = _runtime().sandbox
    assert type(refused.value) is RuntimeRefused
    assert type(refused.value.__cause__) is ActRefusedError
