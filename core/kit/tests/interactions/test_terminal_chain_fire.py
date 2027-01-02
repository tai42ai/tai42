"""A chained run's terminal fire sends the result it is given, settled where it was recorded, along the routing."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tai42_contract.app import TaiApp, tai42_app
from tai42_contract.interactions import (
    CHAINED_PARK_TOKEN_KEY,
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    ChainedResume,
    RunEnd,
    RunFailed,
)

from tai42_kit.interactions.park_adoption import fire_terminal_chain

_KEY = "tai42:chained-park:k1"
_ROUTING = ChainedResume(delivery_tool="deliver_chained_park", chain_key=_KEY, asked_by=("main",))


type _Fired = list[tuple[str, dict[str, Any], tuple[str, ...] | None]]


def _app_noting(fired: _Fired) -> Mock:
    """An app whose tools note each fire in ``fired`` and answer as the outermost one."""

    async def run_tool(
        tool: str,
        payload: dict[str, Any],
        *,
        continues_chain: tuple[str, ...] | None = None,
        raise_failed_result: bool = False,
    ) -> Any:
        fired.append((tool, payload, continues_chain))
        return {"outermost": True}

    app = Mock(spec=TaiApp)
    app.tools = SimpleNamespace(run_tool=run_tool)
    return app


@pytest.mark.parametrize("result", [None, 7, {"a": 1}])
async def test_the_result_fires_as_it_is_along_the_routing(result: Any) -> None:
    fired: _Fired = []
    outcome = await fire_terminal_chain(_ROUTING, result, app=_app_noting(fired))
    assert outcome == {"outermost": True}
    payload = {CHAINED_PARK_TOKEN_KEY: _KEY, "result": result, "status": PARK_COMPLETION_SUCCEEDED}
    assert fired == [("deliver_chained_park", payload, ("main",))]


async def test_an_end_that_names_its_run_fires_the_value_it_holds() -> None:
    fired: _Fired = []
    end = RunEnd(run_delivery_id="r1", result={"a": 1})
    await fire_terminal_chain(_ROUTING, end, app=_app_noting(fired))
    assert fired[0][1] == {CHAINED_PARK_TOKEN_KEY: _KEY, "result": {"a": 1}, "status": PARK_COMPLETION_SUCCEEDED}


async def test_a_failed_end_fires_the_failed_status() -> None:
    fired: _Fired = []
    failure = RunFailed(outcome={"error": "m"})
    await fire_terminal_chain(_ROUTING, failure, app=_app_noting(fired))
    assert fired[0][1] == {
        CHAINED_PARK_TOKEN_KEY: _KEY,
        "result": failure.outcome,
        "status": PARK_COMPLETION_FAILED,
    }


async def test_the_bound_app_is_the_default() -> None:
    fired: _Fired = []
    with tai42_app.bound(_app_noting(fired)):
        assert await fire_terminal_chain(_ROUTING, "x") == {"outermost": True}
    assert len(fired) == 1
