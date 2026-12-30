"""Startup/reload rehydration through the real lifecycle hook.

Where ``test_manager`` drives ``PresetManager.rehydrate()`` directly, these cases
exercise the wired ``@on_startup`` handler
(:func:`instance.rehydrate_versioned_presets_if_store_in_use`) end-to-end: a
persisted versioned preset is re-registered as the app BOOTS, and a stale preset
is QUARANTINED without aborting the boot (which runs under ``raise_on_error=True``).

The store is configured by setting ``TAI_DATABASE_DEFAULT_PG_PASSWORD`` (the gate that
lets the handler open Postgres), and the ``versioning_pg`` fixture points that open at the
in-memory fake — so the boot path runs the true store + engine offline.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import mcp.types
import pytest
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.naming import normalized_name

from .._fakes.preset_ownership import store_preset_body
from ..versioning.conftest import FakeVersioningPg

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather", "echo"]}],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


@pytest.fixture
def store_configured(monkeypatch) -> None:
    """Set the store's DSN env so the boot hook's gate opens Postgres."""
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")


def test_startup_hook_reregisters_versioned_preset(versioning_pg: FakeVersioningPg, store_configured):
    async def run():
        await store_preset_body("ver", "weather", {"units": "v"})
        # Boot: the on_startup handler rehydrates the persisted preset.
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            assert mgr.is_registered("ver")
            assert not mgr.is_quarantined("ver")
            assert await app.tools.run_tool("ver", {"city": "x"}) == {"city": "x", "units": "v"}

    asyncio.run(run())


def test_startup_hook_quarantines_foreign_name_without_bricking_boot(versioning_pg: FakeVersioningPg, store_configured):
    async def run():
        # A persisted preset whose NAME is occupied by the live base tool "echo".
        await store_preset_body("echo", "weather")

        # Boot succeeds (no raise) even though this preset can't register.
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            assert mgr.is_quarantined("echo")
            assert not mgr.is_registered("echo")
            # The foreign tool that owns the name is untouched and still runnable.
            assert await app.tools.run_tool("echo", {"text": "hi"}) == "hi"

    asyncio.run(run())


def test_startup_hook_quarantines_missing_base_tool_without_bricking_boot(
    versioning_pg: FakeVersioningPg, store_configured
):
    async def run():
        await store_preset_body("orphan", "gone_tool", {"units": "v"})
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            assert mgr.is_quarantined("orphan")
            assert not mgr.is_registered("orphan")
            assert "orphan" not in await app.tools.get_tools()

    asyncio.run(run())


def test_startup_hook_skipped_when_store_unconfigured(versioning_pg: FakeVersioningPg, monkeypatch):
    async def run():
        # Skeleton database unconfigured: the boot hook must not touch the store, even
        # though a row exists — so the preset is NOT rehydrated (and no pg read). The
        # seed runs before the gate is closed so a row exists to prove the skip.
        await store_preset_body("ver", "weather", {"units": "v"})
        monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
        # The registry serves what it resolved during the seed until a settings reset.
        reset_all_settings()
        versioning_pg.executed.clear()
        async with app.app_context(_manifest()):
            assert not app.preset_manager.is_registered("ver")
        assert versioning_pg.executed == []  # the gate skipped the Postgres open entirely

    asyncio.run(run())


def test_startup_hook_preset_owned_base_quarantined_either_order(versioning_pg: FakeVersioningPg, store_configured):
    async def run():
        # "chained" precedes "legit" by name (list_presets orders by name), and its
        # base_tool is a preset — quarantined regardless of load order.
        await store_preset_body("legit", "weather", {"units": "v"})
        await store_preset_body("chained", "legit")

        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            assert mgr.is_registered("legit")  # the legitimate preset rebuilt
            assert mgr.is_quarantined("chained")  # the preset-on-preset rejected
            assert not mgr.is_registered("chained")

    asyncio.run(run())


def test_a_preset_over_a_server_that_was_down_at_startup_runs_once_the_server_is_reloaded(
    versioning_pg: FakeVersioningPg, store_configured, monkeypatch: pytest.MonkeyPatch
):
    listed = mcp.types.Tool(name="ping", description="ping", inputSchema={"type": "object", "properties": {}})
    entry = TaiMCPConfig(title="svc", include=[], config=MCPConfig(type="http", url="http://x/mcp"))

    async def run():
        await store_preset_body("late", normalized_name("svc", "ping"))
        monkeypatch.setattr(app, "_probe_mcp", AsyncMock(side_effect=TimeoutError("down")))
        async with app.app_context(Manifest.model_validate({**_MANIFEST, "mcp": [entry.model_dump()]})):
            mgr = app.preset_manager
            assert mgr.is_quarantined("late")

            monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=[listed]))
            await reload_gate.run(lambda: app.admin.reload_mcp("svc"), reimports=False)
            assert mgr.is_registered("late")
            assert not mgr.is_quarantined("late")
            assert "late" in await app.tools.get_tools()

    asyncio.run(run())
