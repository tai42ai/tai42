"""The sessions door at the dispatch seam: its declaration starts nothing, so an outermost ``model-call`` under it is
refused with the seam's words, and a dispatch nested in an open run — a turn's bridge call — meets no door check.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorMayNotStartError
from tai42_contract.states import StateContext
from tai42_kit.doors import lookup_door

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.sessions.doors import API_SESSIONS_DOOR
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.dispatch_scope import nested_in_open_run

tai42_app.bind(app)

_TOOLS = "tests.app._fixtures.run_kind_tools"


def _run(coro_factory: Any) -> Any:
    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({"tools": [{"title": "run-kinds", "module": _TOOLS}]})):
            return await coro_factory()

    return asyncio.run(run())


def _through_sessions() -> StateContext:
    return StateContext(door=API_SESSIONS_DOOR.name, candidates=None, thread=None)


def test_an_outermost_model_call_under_the_sessions_door_is_refused_with_the_seam_words() -> None:
    async def dispatch() -> str:
        assert lookup_door(API_SESSIONS_DOOR.name) == API_SESSIONS_DOOR
        with state_context(_through_sessions()), pytest.raises(DoorMayNotStartError) as caught:
            await app.tools.run_tool("model_job", {"q": "x"})
        return str(caught.value)

    assert _run(dispatch) == "a model-call started through door api:sessions, which is not declared to start it"


def test_a_model_call_nested_in_an_open_run_under_the_sessions_door_meets_no_door_check() -> None:
    async def dispatch() -> Any:
        with state_context(_through_sessions()), nested_in_open_run():
            return await app.tools.run_tool("model_job", {"q": "x"})

    assert _run(dispatch) == "x"
