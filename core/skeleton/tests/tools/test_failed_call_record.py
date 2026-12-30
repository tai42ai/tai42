"""A run that answers a failed call's result: its row says ``error`` with the result's text, no state update applies.

Called directly, through a preset, and through a branch over either, by every in-process door and the MCP edge.
A caller that asks for it gets that failure raised in place of the result.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.errors import ErrorKind, FailedCallResultError, error_kind
from tai42_contract.states import StateAttach, StateBinding, StateUpdate
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolInvocation, reset_current_tool_invocation, set_current_tool_invocation

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_call import edge_call
from .._fakes.mcp_surface import clean_server
from .._fakes.remote_mcp_tool import WireClient, served, tool_result
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.states_facet_writes import RecordingStatesFacet
from .conftest import client_tool_handle

pytestmark = pytest.mark.usefixtures(
    "process_app_bound",
    clean_server.__name__,
    "preset_use_admitted",
    "preset_manager_restored",
    "door_context",
    "as_the_platform",
)

_TOOL = "answer_probe"
_PRESET = "answer_preset"
_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {"title": "answers", "module": "tests.tools._answer_fixtures", "extensions": {_TOOL: [["exta"]]}},
    ],
}
_BINDING = StateBinding(
    states=[
        StateAttach(
            state="status",
            subject_expr=TemplatedText(content='{target_kind: "agent", target_name: "a", kind: "thread", key: "k"}'),
            updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: "called"}]'))],
        )
    ]
)


async def _run_tool(name: str, arguments: dict[str, Any]) -> None:
    await app.tools.run_tool(name, arguments)


async def _handle(name: str, arguments: dict[str, Any]) -> None:
    await (await client_tool_handle(name)).invoke(arguments)


async def _edge(name: str, arguments: dict[str, Any]) -> None:
    await edge_call(name, arguments)


async def _raising(name: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(FailedCallResultError, match=r"^upstream down$") as raised:
        await app.tools.run_tool(name, arguments, raise_failed_result=True)
    assert raised.value.tool_name == name
    assert error_kind(raised.value) is ErrorKind.UNKNOWN


type _Door = Callable[[str, dict[str, Any]], Awaitable[None]]


class _Recorded:
    """The runs index and the states the runs of a test write."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self._rows = install_run_index_store(monkeypatch, RecordingRunIndexStore())
        self._states = RecordingStatesFacet()

    async def call(self, door: _Door, name: str, arguments: dict[str, Any]) -> tuple[str, str | None, int]:
        """The outcome and error of the row of one bound call of ``name`` by ``door``, and the updates it applied."""
        self._states.patch_onto(app._states_facet, self._monkeypatch)
        token = set_current_tool_invocation(
            ToolInvocation(tool_name=name, state_binding=_BINDING, binding_owner="alice")
        )
        try:
            await door(name, arguments)
        finally:
            reset_current_tool_invocation(token)
        [row] = self._rows.terminals
        return row["outcome"], row["error"], len(self._states.applies)


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> _Recorded:
    return _Recorded(monkeypatch)


@pytest.mark.parametrize("door", [_run_tool, _handle, _edge])
@pytest.mark.parametrize("way", [_TOOL, _PRESET, f"{_TOOL}_exta", f"{_PRESET}_exta"])
@pytest.mark.parametrize(
    ("case", "expected"), [("failed", ("error", "upstream down", 0)), ("text", ("success", None, 1))]
)
def test_a_failed_calls_result_is_the_runs_failure(
    recorded: _Recorded, door: _Door, way: str, case: str, expected: tuple[str, str | None, int]
) -> None:
    async def run() -> None:
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            await app.preset_manager.register(_PRESET, _TOOL, {}, [["exta"]], "d")
            assert await recorded.call(door, way, {"case": case}) == expected

    asyncio.run(run())


@pytest.mark.parametrize("way", [_TOOL, _PRESET, f"{_TOOL}_exta", f"{_PRESET}_exta"])
def test_a_failed_calls_result_is_raised_where_the_caller_asks_it_and_its_row_stays_the_failure(
    recorded: _Recorded, way: str
) -> None:
    async def run() -> None:
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            await app.preset_manager.register(_PRESET, _TOOL, {}, [["exta"]], "d")
            assert await recorded.call(_raising, way, {"case": "failed"}) == ("error", "upstream down", 0)

    asyncio.run(run())


@pytest.mark.parametrize("raised", [False, True], ids=["returned", "raised"])
def test_a_failed_calls_result_reaches_its_caller_as_it_asked(raised: bool) -> None:
    async def run() -> None:
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            if raised:
                await _raising(_TOOL, {"case": "failed"})
            else:
                assert (await app.tools.run_tool(_TOOL, {"case": "failed"}))["isError"] is True
            assert await app.tools.run_tool(_TOOL, {"case": "text"}, raise_failed_result=raised) == "hi"

    asyncio.run(run())


@pytest.mark.parametrize("door", [_run_tool, _handle, _edge])
def test_a_mounted_servers_error_result_is_the_runs_failure(recorded: _Recorded, door: _Door) -> None:
    async def run() -> None:
        client = WireClient(tool_result("no such item", is_error=True))
        async with served({"type": "object", "properties": {}}, client) as tool:
            assert await recorded.call(door, tool, {}) == ("error", "no such item", 0)

    asyncio.run(run())
