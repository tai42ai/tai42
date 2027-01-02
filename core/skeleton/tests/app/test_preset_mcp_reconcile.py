"""Preset reconciliation across scoped MCP reload / deregister.

Drives the REAL app (``instance.app``) with a faked MCP probe so an MCP server
binds a base tool a preset is then built over, and exercises the three
interactions the reconciliation seam covers:

* ``reload_mcp`` rebinds the base — the dependent preset is re-registered from its
  spec so its ``TransformedTool`` tracks the freshly-bound base (not the stale
  pre-reload one);
* ``deregister_mcp`` removes the base — a dependent preset is quarantined
  (``conflicted``);
* a server's tools bind whatever the stored presets are called, with no read of the preset store.

It also drives a boot whose preset store cannot be read and the schema gate at the head of an
epoch build.

The store is the stateful in-memory fake (the ``versioning_pg`` fixture); the probe is mocked,
so no network or live database is touched.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import pytest
import tai42_kit.db.migrations as kit_migrations
from fastmcp.tools import Tool
from fastmcp.tools.tool_transform import TransformedTool
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_contract.presets import PresetSpec
from tai42_kit.db import ComponentStatus, MigrationScript

import tai42_skeleton.versioning.store as store_module
from tai42_skeleton.app import instance
from tai42_skeleton.app.lifecycle.errors import LifecycleHandlersError
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.db import boot_gate
from tai42_skeleton.db.boot_gate import SchemaOutOfDateError
from tai42_skeleton.manifest import Manifest

from .._fakes.client_ctx import client_ctx_raising
from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._fakes.preset_ownership import DEPLOYMENT_PRESET, store_preset_body
from ._fixtures.reload import reload_with

pytestmark = [
    pytest.mark.usefixtures("door_context"),
    pytest.mark.usefixtures(presets_and_tools_removed_after.__name__),
    pytest.mark.usefixtures("ownership_gate_off"),
]


class _FakeMcpTool:
    name = "ping"
    description = "ping"
    inputSchema: ClassVar[dict] = {"type": "object", "properties": {}}
    outputSchema: ClassVar[dict] = {}
    title = None
    annotations = None
    icons = None


def _cfg(title: str = "svc") -> TaiMCPConfig:
    return TaiMCPConfig(title=title, include=[], config=MCPConfig(type="http", url="http://x/mcp"))


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather", "echo"]}],
            "mcp": [_cfg("svc").model_dump()],
        }
    )


# Reload/deregister are driven through the reload gate — the real production path
# (``routers/manifest`` and the builtin MCP tool call them exactly this way). The
# gate holds the reload lock and awaits the async admin door on the serving loop,
# where the preset reconcile it drives runs too.
async def _reload_mcp(title: str) -> dict[str, Any]:
    return await reload_gate.run(lambda: instance.app.admin.reload_mcp(title), reimports=False)


async def _deregister_mcp(title: str) -> dict[str, Any]:
    return await reload_gate.run(lambda: instance.app.admin.deregister_mcp(title), reimports=False)


async def _register_versioned(name: str, base_tool: str) -> None:
    await instance.app.presets.store.create_preset(
        PresetSpec(name=name, description="d", base_tool=base_tool, fixed_kwargs={}),
        extensions=[],
        ownership=DEPLOYMENT_PRESET,
    )
    body = await instance.app.presets.store.get_active_body(name)
    await instance.app.preset_manager.register(name, body.base_tool, body.fixed_kwargs, [], body.description)


async def _parent_of(name: str) -> Tool:
    """The tool the transformed tool ``name`` was made from."""
    tool = await instance.app.tools.get_tool(name)
    assert isinstance(tool, TransformedTool)
    return tool.parent_tool


def test_reload_mcp_reregisters_dependent_preset_over_new_base(versioning_pg, monkeypatch):
    async def run():
        monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[_FakeMcpTool()]))
        async with instance.app.app_context(_manifest()):
            assert "svc__ping" in await instance.app.tools.get_tools()
            # A preset over the MCP base tool.
            await instance.app.preset_manager.register("myp", "svc__ping", {}, [], "d")
            old_parent = await _parent_of("myp")

            await _reload_mcp("svc")

            # The preset survives AND its transform now tracks the freshly-bound base
            # (the reconciliation re-registered it from spec, not the stale closure).
            assert instance.app.preset_manager.is_registered("myp")
            new_base = await instance.app.tools.get_tool("svc__ping")
            new_parent = await _parent_of("myp")
            assert new_parent is new_base
            assert new_parent is not old_parent

    asyncio.run(run())


def test_deregister_mcp_quarantines_dependent_presets(versioning_pg, monkeypatch):
    async def run():
        monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[_FakeMcpTool()]))
        async with instance.app.app_context(_manifest()):
            await _register_versioned("verp", "svc__ping")

            await _deregister_mcp("svc")

            mgr = instance.app.preset_manager
            # The base vanished, so the dependent preset is quarantined — its store
            # row surfaces as ``conflicted`` rather than staying bound to a gone base.
            assert mgr.is_quarantined("verp")
            assert not mgr.is_registered("verp")
            assert "verp" not in await instance.app.tools.get_tools()

    asyncio.run(run())


def test_deregister_store_less_reconcile_opens_no_store(monkeypatch):
    # A store-less deployment (the skeleton database unconfigured): reconcile
    # rebinds/quarantines from the in-memory spec map alone and NEVER opens the
    # versioned Postgres store.
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)

    forbid_client_ctx = client_ctx_raising(AssertionError, "versioned store opened in a store-less deployment")

    monkeypatch.setattr(store_module, "client_ctx", forbid_client_ctx)

    async def run():
        monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[_FakeMcpTool()]))
        async with instance.app.app_context(_manifest()):
            # A preset over the MCP base tool, bound directly.
            await instance.app.preset_manager.register("depp", "svc__ping", {}, [], "d")

            await _deregister_mcp("svc")

            # The base vanished, so the dependent preset is quarantined — reconcile
            # reads only the in-memory spec map, opening no store connection.
            mgr = instance.app.preset_manager
            assert not mgr.is_registered("depp")
            assert mgr.is_quarantined("depp")
            assert "depp" not in await instance.app.tools.get_tools()

    asyncio.run(run())


def _raise_on_population_read(monkeypatch) -> None:
    async def broken(self):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(type(instance.app.presets), "list_active_versioned_bodies", broken)


def test_a_servers_tool_binds_under_its_served_name_whatever_the_stored_presets_are_called(versioning_pg, monkeypatch):
    async def run():
        await store_preset_body("svc__ping", "echo")
        monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[_FakeMcpTool()]))
        async with instance.app.app_context(_manifest()):
            assert instance.app._mcp_bound_tools["svc"] == {"svc__ping"}
            assert instance.app.preset_manager.is_quarantined("svc__ping")
            assert not instance.app.preset_manager.is_registered("svc__ping")

    asyncio.run(run())


def test_a_reload_binds_a_servers_tools_with_no_read_of_the_preset_store(versioning_pg, monkeypatch):
    async def run():
        monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[_FakeMcpTool()]))
        async with instance.app.app_context(_manifest()):
            _raise_on_population_read(monkeypatch)
            assert await _reload_mcp("svc") == {"title": "svc", "status": "ok", "tools": ["svc__ping"]}

    asyncio.run(run())


def test_boot_fails_on_an_unreadable_preset_store(versioning_pg, monkeypatch):
    async def run():
        monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[_FakeMcpTool()]))
        _raise_on_population_read(monkeypatch)
        with pytest.raises(LifecycleHandlersError, match="connection refused"):
            async with instance.app.app_context(_manifest()):
                pass

    asyncio.run(run())


def test_no_skeleton_database_opens_no_store_and_binds_every_served_name(monkeypatch):
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)

    forbid_client_ctx = client_ctx_raising(AssertionError, "versioned store opened with no skeleton database")

    monkeypatch.setattr(store_module, "client_ctx", forbid_client_ctx)

    async def run():
        monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[_FakeMcpTool()]))
        async with instance.app.app_context(_manifest()):
            assert instance.app._mcp_bound_tools["svc"] == {"svc__ping"}
            result = await _reload_mcp("svc")
            assert result["tools"] == ["svc__ping"]

    asyncio.run(run())


def _pending_skeleton_chain(monkeypatch) -> None:
    """The real schema gate over a configured skeleton database whose chain has a pending migration."""
    monkeypatch.setattr(boot_gate, "component_store_configured", lambda component: True)
    monkeypatch.setattr(boot_gate, "component_store_settings", lambda component: SimpleNamespace(pg_dsn="dsn"))
    pending = MigrationScript(version=2, name="add_thing", filename="0002_add_thing.sql", checksum="c", sql="")

    async def status(entries):
        return [ComponentStatus(component="skeleton", applied_versions=(1,), pending=(pending,), mismatches=())]

    monkeypatch.setattr(kit_migrations, "migration_status", status)


def _store_spy(monkeypatch) -> list[str]:
    opened: list[str] = []

    async def spy(self):
        opened.append("read")
        return {}

    monkeypatch.setattr(type(instance.app.presets), "list_active_versioned_bodies", spy)
    return opened


_MIGRATE_FIX = "Run 'tai db migrate' to apply the pending migrations, then try again."


def test_boot_refuses_a_pending_migration_before_any_probe_or_store_read(versioning_pg, monkeypatch):
    async def run():
        probe = AsyncMock(return_value=[_FakeMcpTool()])
        monkeypatch.setattr(instance.app, "_probe_mcp", probe)
        opened = _store_spy(monkeypatch)
        _pending_skeleton_chain(monkeypatch)
        with pytest.raises(SchemaOutOfDateError) as excinfo:
            async with instance.app.app_context(_manifest()):
                pass
        assert str(excinfo.value).endswith(_MIGRATE_FIX)
        probe.assert_not_called()
        assert opened == []

    asyncio.run(run())


@pytest.mark.usefixtures("as_the_platform")
def test_full_reload_refuses_a_pending_migration_and_the_live_epoch_keeps_serving(versioning_pg, monkeypatch):
    async def run():
        probe = AsyncMock(return_value=[_FakeMcpTool()])
        monkeypatch.setattr(instance.app, "_probe_mcp", probe)
        async with instance.app.app_context(_manifest()):
            probe.reset_mock()
            opened = _store_spy(monkeypatch)
            _pending_skeleton_chain(monkeypatch)
            with pytest.raises(SchemaOutOfDateError) as excinfo:
                await reload_with(instance.app, _manifest())
            assert str(excinfo.value).endswith(_MIGRATE_FIX)
            probe.assert_not_called()
            assert opened == []
            assert await instance.app.tools.run_tool("echo", {"text": "hi"}) == "hi"
            assert "svc__ping" in await instance.app.tools.get_tools()

    asyncio.run(run())
