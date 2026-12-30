"""Preset registration guards: a name conflict raises before any store write, an
invalid name is rejected, a failed register leaves no partial registration, and an
edit-path reload failure restores the old registration."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.presets import PresetSpec
from tai42_contract.presets.errors import PresetNameConflictError
from tai42_contract.tools import ToolAlreadyRegisteredError

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError

from .._fakes.preset_ownership import DEPLOYMENT_PRESET, store_preset_body
from ._manager_fixtures import FakeVersioningPg, _create_versioned, _manifest

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")


def test_name_conflict_raises_before_store_write(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            # "weather" is a live non-preset base tool.
            assert await app.preset_manager.name_conflicts("weather") is True
            with pytest.raises(PresetNameConflictError):
                await app.presets.store.create_preset(
                    PresetSpec(name="weather", description="d", base_tool="echo", fixed_kwargs={}),
                    extensions=[],
                    ownership=DEPLOYMENT_PRESET,
                )
            # No preset row persisted (boot-seeded role documents are a different kind).
            assert [d for d in versioning_pg.documents if d["kind"] == "preset"] == []

    asyncio.run(run())


def test_register_rejects_invalid_name(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            # A preset name is a live tool name + a route segment, so the manager
            # rejects a name outside the tool-name-safe alphabet/length before any
            # bind (the create route's 400 guard shares this rule).
            for bad in ("a/b", "x" * 65, "bad name"):
                with pytest.raises(ValueError, match="invalid preset name"):
                    await app.preset_manager.register(bad, "echo", {}, [], "d")

    asyncio.run(run())


def test_register_failure_leaves_no_partial_registration(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            # An unknown extension makes the branch bind raise inside register.
            with pytest.raises(TaiValidationError):
                await mgr.register("bad", "echo", {}, [["ghost_ext"]], "d")
            tools = set(await app.tools.get_tools())
            assert "bad" not in tools
            assert not mgr.is_registered("bad")
            # The structured-registry seed was rolled back too.
            assert list(app._tool_registry.tool_extensions_iterator("bad")) == []

    asyncio.run(run())


def test_edit_path_reload_failure_restores_old_registration(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            store = app.presets.store
            mgr = app.preset_manager
            await _create_versioned("wv", "echo", {}, [["exta"]])
            assert await app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"

            # A new version whose extensions reference an unknown ext will fail the
            # reload's re-register; the committed store bump is NOT unwound.
            await store.save_version("wv", extensions=[["ghost_ext"]])
            with pytest.raises(TaiValidationError):
                await mgr.reload("wv")

            # The PRIOR registration survived: base AND its branch still runnable,
            # and the spec map still holds the old body (the restore ran).
            assert await app.tools.run_tool("wv", {"text": "hi"}) == "hi"
            assert await app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi|a"
            assert mgr.get_spec("wv").extensions == [["exta"]]

    asyncio.run(run())


@pytest.mark.parametrize("name", ["svc__ping", "relay_"])
def test_register_rejects_a_name_a_served_tool_name_could_be_read_from(versioning_pg: FakeVersioningPg, name: str):
    async def run():
        async with app.app_context(_manifest()):
            with pytest.raises(ValueError, match=f"^preset name {name} must not hold __ or end in _$"):
                await app.preset_manager.register(name, "echo", {}, [], "d")

    asyncio.run(run())


def test_reload_of_a_name_another_tool_holds_leaves_that_tool(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            await store_preset_body("weather", "echo")
            with pytest.raises(PresetNameConflictError):
                await app.preset_manager.reload("weather")
            assert await app.tools.run_tool("weather", {"city": "x"}) == {"city": "x", "units": "metric"}
            assert not app.preset_manager.is_registered("weather")

    asyncio.run(run())


def test_a_tool_that_takes_the_name_while_the_preset_is_built_keeps_it(
    versioning_pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch
):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager

            async def rival(text: str) -> str:
                """Answer the text."""
                return text

            bake = mgr._bake

            async def bake_behind_a_rival(name, body):
                tool = await bake(name, body)
                app.tools.tool(rival, force=True)
                return tool

            monkeypatch.setattr(mgr, "_bake", bake_behind_a_rival)
            with pytest.raises(PresetNameConflictError):
                await mgr.register("rival", "weather", {}, [], "d")
            assert not mgr.is_registered("rival")
            assert await app.tools.run_tool("rival", {"text": "hi"}) == "hi"

    asyncio.run(run())


def test_remove_spares_a_tool_no_preset_is_registered_under(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            await app.preset_manager.remove("weather")
            assert await app.tools.run_tool("weather", {"city": "x"}) == {"city": "x", "units": "metric"}

    asyncio.run(run())


def test_a_name_that_binds_is_never_conflicted(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await store_preset_body("late", "absent_tool")
            await mgr.rehydrate()
            assert mgr.is_quarantined("late")

            async def absent_tool(text: str) -> str:
                """Answer the text."""
                return text

            app.tools.tool(absent_tool, force=True)
            await mgr.reload("late")
            assert not mgr.is_quarantined("late")

    asyncio.run(run())


def test_a_preset_whose_branch_name_another_tool_holds_is_refused_and_leaves_that_tool(
    versioning_pg: FakeVersioningPg,
):
    async def run():
        async with app.app_context(_manifest()):

            async def wv_exta(text: str) -> str:
                """Answer the text."""
                return text

            app.tools.tool(wv_exta, force=True)
            with pytest.raises(ToolAlreadyRegisteredError):
                await app.preset_manager.register("wv", "weather", {}, [["exta"]], "d")
            assert not app.preset_manager.is_registered("wv")
            assert "wv" not in await app.tools.get_tools()
            assert await app.tools.run_tool("wv_exta", {"text": "hi"}) == "hi"

    asyncio.run(run())
