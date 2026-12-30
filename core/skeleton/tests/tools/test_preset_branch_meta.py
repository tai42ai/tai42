"""An extension branch of a preset carries the meta its base tool declares, and its own timeout with it."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.tools import TOOL_META_CRASH_RESUME, TOOL_META_HIDDEN, TOOL_META_TURN_TIMEOUT_SECONDS
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.tool_runs.reconcile import _tool_declares_crash_resume

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures(
    "process_app_bound", clean_server.__name__, "preset_use_admitted", "door_context", "as_the_platform"
)

_NAMES = ["report", "p", "p_plainwrap", "p_over_branch"]


async def _register(meta: dict[str, Any] | None) -> None:
    """The tool ``report``, a preset with an extension over it, and a preset over that branch."""

    async def report() -> str:
        """Outlast the deployment's turn timeout."""
        await asyncio.sleep(0.6)
        return "built"

    app.tools.tool(force=True, meta=meta)(report)
    await app.preset_manager.register("p", "report", {}, [["plainwrap"]], "d")
    await app.preset_manager.register("p_over_branch", "p_plainwrap", {}, [], "d")


def _manifest() -> Manifest:
    return Manifest.model_validate({"extensions_modules": ["tests.app._fixtures.pause_extensions"], "tools": []})


@pytest.fixture
def short_deployment_turns(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_TURN_TIMEOUT_SECONDS", "0.2")
    reset_all_settings()
    yield
    monkeypatch.undo()
    reset_all_settings()


@pytest.mark.parametrize("name", _NAMES)
def test_a_tools_own_timeout_stands_over_a_shorter_deployments_on_a_presets_branch(short_deployment_turns, runs, name):
    async def run() -> Any:
        async with app.app_context(_manifest()):
            await _register({TOOL_META_TURN_TIMEOUT_SECONDS: 30})
            return await app.tools.run_tool(name, {})

    assert asyncio.run(run()) == "built"


def test_a_presets_branch_over_a_tool_with_no_timeout_is_cut_at_the_deployments(short_deployment_turns, runs):
    async def run() -> None:
        async with app.app_context(_manifest()):
            await _register(None)
            with pytest.raises(TurnTimeoutError, match=r"turn exceeded the 0\.2s turn timeout"):
                await app.tools.run_tool("p_plainwrap", {})

    asyncio.run(run())


def test_every_name_over_a_tool_carries_the_meta_it_declares():
    meta = {TOOL_META_CRASH_RESUME: True, TOOL_META_HIDDEN: True, "acme/note": "kept"}

    async def run() -> None:
        async with app.app_context(_manifest()):
            await _register(meta)
            for name in _NAMES:
                assert (await app.tools.get_tool(name)).meta == meta, name
                assert await _tool_declares_crash_resume(name), name

    asyncio.run(run())
