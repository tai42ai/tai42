"""Every refusal of a kind's call on its runtime raises the contract's ``SessionRuntimeRefusedError``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest
from tai42_contract.agent_kinds import SessionRuntimeRefusedError
from tai42_contract.interactions.models.formats import AnswerFormat

from tai42_skeleton.sessions.actor.engine_gone import REPORTED_DURING_START, report_engine_gone
from tai42_skeleton.sessions.actor.held import Hold
from tai42_skeleton.sessions.actor.runtime import HolderRuntime
from tai42_skeleton.sessions.writes import LeaseLostError

from .conftest import held_session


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
    with pytest.raises(SessionRuntimeRefusedError, match=rf"^{text}$"):
        await act()


async def test_an_act_through_a_hold_that_has_ended_raises_the_contract_s_refusal() -> None:
    with pytest.raises(SessionRuntimeRefusedError, match=r"^the hold on session s-1 has ended$"):
        await report_engine_gone(held_session(Hold("t-1", ended=True)), "the engine broke")


async def test_an_engine_s_end_reported_during_its_start_raises_the_contract_s_refusal() -> None:
    held = held_session(Hold("t-1"))
    held.engine_call = "start"
    with pytest.raises(SessionRuntimeRefusedError, match=rf"^{REPORTED_DURING_START}$"):
        await report_engine_gone(held, "the engine broke")


def test_a_write_whose_lease_is_lost_raises_the_contract_s_refusal() -> None:
    with pytest.raises(SessionRuntimeRefusedError, match=r"^the lease on session s-1 is no longer this holder's$"):
        raise LeaseLostError("s-1")
