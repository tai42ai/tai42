"""A door's result check carried through the shared run_tool/dispatch_scope chokepoint.

The check a door deposits on the ambient ``ToolInvocation`` survives the dispatch's re-deposit for
the OUTERMOST dispatch, so the started run reads it; a dispatch nested inside that run reads none.
Deposited composed (:func:`~tai42_skeleton.tools.result_check.terminal_result_check`), it
judges the value after the live output stage of a preset over the running tool. The outermost
dispatch's door run applies the check to the run's clean terminal inside the run's runs-index row,
so a refused run's row records the failure its door delivers.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.interactions import RunTerminalFailed
from tai42_contract.states import StateBinding, StateUpdate
from tai42_contract.template import TemplatedText
from tai42_contract.tools import (
    ResultRefused,
    ToolInvocation,
    current_tool_invocation,
    reset_current_tool_invocation,
    result_refused_outcome,
    set_current_tool_invocation,
)

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.result_check import terminal_result_check

from .test_dispatch_scope_binding import _attach, _FakeStates
from .test_serialize_suspended import _spy_runs_index


class _DoorCheck:
    def __init__(self, refused: Any = None) -> None:
        self.seen: list[Any] = []
        self._refused = refused

    async def __call__(self, result: Any, /) -> None:
        self.seen.append(result)
        if self._refused is not None and result == self._refused:
            raise ResultRefused("no")


def test_the_outermost_dispatch_carries_the_check_and_a_nested_one_reads_none() -> None:
    seen: dict[str, Any] = {}
    door = _DoorCheck()

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def inner_step(x: int) -> dict:
                invocation = current_tool_invocation()
                seen["inner"] = invocation.result_check if invocation is not None else None
                return {"x": x}

            @app.tools.tool(force=True)
            async def outer_step(x: int) -> dict:
                invocation = current_tool_invocation()
                seen["outer"] = invocation.result_check if invocation is not None else None
                return await app.tools.run_tool("inner_step", {"x": x})

            token = set_current_tool_invocation(ToolInvocation(tool_name="outer_step", result_check=door))
            try:
                await app.tools.run_tool("outer_step", {"x": 1})
            finally:
                reset_current_tool_invocation(token)

    asyncio.run(run())
    assert seen["outer"] is door
    assert seen["inner"] is None


def test_a_dispatch_with_no_check_carries_none() -> None:
    seen: dict[str, Any] = {}

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def lone_step(x: int) -> dict:
                invocation = current_tool_invocation()
                seen["check"] = invocation.result_check if invocation is not None else "no invocation"
                return {"x": x}

            await app.tools.run_tool("lone_step", {"x": 1})

    asyncio.run(run())
    assert seen["check"] is None


def _run_under_preset(output_map: str, door: _DoorCheck) -> dict[str, Any]:
    """Run a preset with ``output_map`` over a tool that applies the deposited check to its raw result."""
    seen: dict[str, Any] = {}

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def checked_step() -> dict:
                invocation = current_tool_invocation()
                assert invocation is not None
                assert invocation.result_check is not None
                raw = {"v": "raw value"}
                try:
                    await invocation.result_check(raw)
                except ResultRefused as exc:
                    seen["refused"] = exc.reason
                return raw

            await app.preset_manager.register("mapped_step", "checked_step", {}, [], "d", output_map=output_map)
            check = terminal_result_check("mapped_step", door)
            token = set_current_tool_invocation(ToolInvocation(tool_name="mapped_step", result_check=check))
            try:
                seen["returned"] = await app.tools.run_tool("mapped_step", {})
            except Exception as exc:
                seen["raised"] = exc
            finally:
                reset_current_tool_invocation(token)

    asyncio.run(run())
    return seen


def test_the_check_judges_the_value_after_a_presets_live_output_stage() -> None:
    door = _DoorCheck()
    seen = _run_under_preset("{mapped: .v}", door)
    # The running tool applies the deposited check, then the door run applies it to the terminal.
    assert door.seen == [{"mapped": "raw value"}, {"mapped": "raw value"}]
    assert seen["returned"] == {"mapped": "raw value"}
    assert "refused" not in seen


def test_a_live_output_stage_refusal_reaches_the_running_tool_as_result_refused() -> None:
    door = _DoorCheck()
    seen = _run_under_preset('error("no")', door)
    assert door.seen == []
    assert "mapped_step" in seen["refused"]


@pytest.fixture(autouse=True)
def _no_ambient_invocation() -> None:
    assert current_tool_invocation() is None


def _run_refused_preset(monkeypatch: pytest.MonkeyPatch, binding: StateBinding | None) -> dict[str, Any]:
    """Dispatch a registered preset, over a tool that never consults the deposit, under a refusing check."""
    seen: dict[str, Any] = {"rows": _spy_runs_index(monkeypatch)}
    fake = _FakeStates(record={})
    seen["applies"] = fake.applies

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)

            @app.tools.tool(force=True)
            async def plain_step() -> dict:
                return {"ok": 1}

            await app.preset_manager.register("refused_step", "plain_step", {}, [], "d", state_binding=binding)
            door = _DoorCheck(refused={"ok": 1})
            token = set_current_tool_invocation(
                ToolInvocation(tool_name="refused_step", result_check=terminal_result_check("refused_step", door))
            )
            try:
                await app.tools.run_tool("refused_step", {})
            except RunTerminalFailed as exc:
                seen["raised"] = exc
            finally:
                reset_current_tool_invocation(token)

    asyncio.run(run())
    return seen


def test_a_refused_start_records_its_row_failed_and_applies_no_update(monkeypatch: pytest.MonkeyPatch) -> None:
    binding = StateBinding(
        states=[_attach(updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["v"], value: .ok}]'))])]
    )
    seen = _run_refused_preset(monkeypatch, binding)
    assert seen["raised"].outcome == result_refused_outcome("no")
    assert [row["outcome"] for row in seen["rows"]] == ["error"]
    assert seen["applies"] == []


def test_a_refused_run_with_no_binding_records_its_row_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _run_refused_preset(monkeypatch, None)
    assert seen["raised"].outcome == result_refused_outcome("no")
    assert [row["outcome"] for row in seen["rows"]] == ["error"]
