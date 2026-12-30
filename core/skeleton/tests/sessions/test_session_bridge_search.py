"""The bridge's ``search``: a ``max_results`` below 1 is refused, and the kind reads the contract's refusal."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, cast

import pytest
from tai42_contract.agent_kinds import BridgeCallResult, BridgeTool, RuntimeRefused, ToolBridge

from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.actor.bridge import ActingTurn, SessionBridge
from tai42_skeleton.sessions.actor.held import Hold, TurnBind
from tai42_skeleton.sessions.actor.runtime import HolderRuntime

from .conftest import held_session, no_asker, running_turn


async def _no_logged_result(call_id: str) -> BridgeCallResult | None:
    raise AssertionError("the search read the log")


async def _no_write(event: str, data: dict[str, Any]) -> None:
    raise AssertionError("the search wrote the log")


async def _no_end(data: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    raise AssertionError("the search wrote a call's end")


async def _no_bind() -> TurnBind:
    raise AssertionError("the search read the bind")


def _no_child(task: asyncio.Task[Any]) -> None:
    raise AssertionError("the search started a call")


class _ListedBridge(SessionBridge):
    async def list(self) -> Sequence[BridgeTool]:
        return [BridgeTool(name=f"notes_{n}", description="notes") for n in range(3)]


def _bridge() -> SessionBridge:
    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=_no_bind, child_ended=_no_child)
    return _ListedBridge(
        acting, asker=no_asker, logged_result=_no_logged_result, write_event=_no_write, write_end=_no_end
    )


class _BridgeActs:
    """The holder's acts that hand every runtime ``bridge``."""

    def __init__(self, bridge: ToolBridge) -> None:
        self._bridge = bridge

    def bridge_for(self, *, work_id: str | None, turn: int | None) -> ToolBridge:
        return self._bridge


@pytest.mark.parametrize("max_results", [0, -1])
async def test_a_search_asking_fewer_than_one_result_is_refused(max_results: int) -> None:
    with pytest.raises(ActRefusedError, match=f"max_results must be at least 1, got {max_results}"):
        await _bridge().search("notes", max_results)


@pytest.mark.parametrize("max_results", [0, -1])
async def test_a_search_asking_fewer_than_one_result_reaches_the_kind_as_the_contracts_refusal(
    max_results: int,
) -> None:
    held = held_session(Hold("t-1"))
    held.turn = running_turn(input_id=None, door="engine")
    runtime = HolderRuntime(held, cast(Any, _BridgeActs(_bridge())))

    with pytest.raises(RuntimeRefused, match=rf"^max_results must be at least 1, got {max_results}$") as refused:
        await runtime.bridge.search("notes", max_results)

    assert type(refused.value) is RuntimeRefused
    assert type(refused.value.__cause__) is ActRefusedError


async def test_a_search_answers_at_most_max_results() -> None:
    assert [tool.name for tool in await _bridge().search("notes", 2)] == ["notes_0", "notes_1"]
