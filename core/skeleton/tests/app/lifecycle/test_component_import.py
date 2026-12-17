"""Manifest module import into the serving surface: the shared boot-abort seam for every
manifest-declared module (additive roles and scalar slots), extensions/tools validation, and
the ``_initialize_components`` MCP-load seam."""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tai42_skeleton.app import lifecycle as lifecycle_module
from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace import compat as mkt_compat
from tai42_skeleton.marketplace.compat import CompatVerdict, CorePluginBootError
from tai42_skeleton.marketplace.installed_packages import InstalledPackages
from tai42_skeleton.tools import mcp_health

from ...db import _chain_plugin
from .._fixtures.reload import reload_with
from ._doubles import _cfg, _FakeMcpTool, _Mixin


def _boot(manifest: Manifest) -> None:
    """Enter the process app's context on ``manifest``; a start that refuses raises out of it."""

    async def run() -> None:
        async with app.app_context(manifest):
            pass  # pragma: no cover — every caller's start refuses before the body runs

    asyncio.run(run())


def test_webhook_verifier_modules_import_registers_verifier():
    # A manifest ``webhook_verifier_modules`` entry is imported at app load like
    # the lifecycle modules; its import-time register(...) side-effect lands in
    # the verifier registry, and a reload (which resets the registry, then
    # re-imports) re-registers cleanly rather than tripping the duplicate guard.
    manifest = Manifest.model_validate({"webhook_verifier_modules": ["tests.app._fixtures.webhook_verifier_mod"]})

    async def run():
        async with app.app_context(manifest):
            assert app.webhook_verifiers.get("fixture_verifier") is not None
            await reload_with(app, manifest)
            assert app.webhook_verifiers.get("fixture_verifier") is not None

    asyncio.run(run())


def test_webhook_verifier_modules_import_failure_aborts_boot():
    # A manifest-declared verifier module that fails to import aborts boot through the
    # shared abort seam, naming the module, its kind and the reason.
    manifest = Manifest.model_validate({"webhook_verifier_modules": ["totally_bogus_verifier_pkg"]})

    with pytest.raises(
        CorePluginBootError, match="webhook_verifier plugin 'totally_bogus_verifier_pkg' failed to import"
    ):
        _boot(manifest)


def test_channel_modules_import_registers_channel():
    # A manifest ``channel_modules`` entry is imported at app load like the
    # verifier modules; its import-time register(...) side-effect lands in the
    # channel registry, and a reload (which resets the registry, then
    # re-imports) re-registers cleanly rather than tripping the duplicate guard.
    manifest = Manifest.model_validate({"channel_modules": ["tests.app._fixtures.channel_mod"]})

    async def run():
        async with app.app_context(manifest):
            assert app.channels.get("fixture_channel") is not None
            await reload_with(app, manifest)
            assert app.channels.get("fixture_channel") is not None

    asyncio.run(run())


def test_channel_modules_import_failure_aborts_boot():
    # A manifest-declared channel module that fails to import aborts boot, naming the
    # module, its kind and the reason — the server never comes up missing a channel.
    manifest = Manifest.model_validate({"channel_modules": ["totally_bogus_channel_pkg"]})

    with pytest.raises(CorePluginBootError, match="channel plugin 'totally_bogus_channel_pkg' failed to import"):
        _boot(manifest)


def test_reload_dropping_channel_module_unregisters_channel():
    # The per-start reset is real: a reload to a manifest without the channel
    # module leaves the dropped channel unresolvable, never lingering.
    with_channel = Manifest.model_validate({"channel_modules": ["tests.app._fixtures.channel_mod"]})
    empty = Manifest.model_validate({})

    async def run():
        async with app.app_context(with_channel):
            assert app.channels.get("fixture_channel") is not None
            await reload_with(app, empty)
            with pytest.raises(KeyError, match="unknown channel"):
                app.channels.get("fixture_channel")

    asyncio.run(run())


def test_reload_dropping_prompt_module_removes_its_prompts():
    # Reload removes stale prompts symmetrically with tools: a reload dropping the
    # prompt-owning module leaves NONE of its prompts live.
    with_prompt = Manifest.model_validate({"lifecycle_modules": ["tests.app._fixtures.prompt_mod"]})
    empty = Manifest.model_validate({})

    async def run():
        async with app.app_context(with_prompt):
            names = {p.name for p in await app._fast_mcp.list_prompts()}
            assert "fixture_prompt" in names
            await reload_with(app, empty)
            names = {p.name for p in await app._fast_mcp.list_prompts()}
            assert "fixture_prompt" not in names

    asyncio.run(run())


def test_initialize_components_loads_and_records_failed_mcp(monkeypatch):
    # A manifest MCP whose probe times out is skipped + recorded, not fatal.
    manifest = Manifest.model_validate({"mcp": [_cfg("downsvc").model_dump()]})
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(side_effect=TimeoutError("slow")))

    async def run():
        async with app.app_context(manifest):
            assert app.admin.list_failed_mcps() == [
                {
                    "title": "downsvc",
                    "status": "unavailable",
                    "category": "unreachable",
                    "message": "slow",
                    "http_status": None,
                }
            ]

    asyncio.run(run())


def test_initialize_components_binds_probed_mcp_tools(monkeypatch):
    manifest = Manifest.model_validate({"mcp": [_cfg("upsvc").model_dump()]})
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=[_FakeMcpTool()]))

    async def run():
        async with app.app_context(manifest):
            status = app.admin.live_mcp_status()
            assert "upsvc" in status["bound"]

    asyncio.run(run())


def test_initialize_components_prunes_health_to_configured_titles(monkeypatch):
    """A fresh epoch's MCP load prunes the health store to the CONFIGURED titles: a
    title dropped from the manifest loses its history, while a configured title keeps
    it — even when that title probed unavailable this build."""
    mcp_health._HEALTH.clear()
    manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    # "svc" probes unavailable this build (lands in failures), so its history must
    # survive; "gone" is not in config and must be pruned.
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(side_effect=TimeoutError("slow")))
    mcp_health.record_success("svc")
    mcp_health.record_failure("gone", RuntimeError("was removed"))

    async def run():
        async with app.app_context(manifest):
            assert "svc" in mcp_health._HEALTH
            assert "gone" not in mcp_health._HEALTH

    try:
        asyncio.run(run())
    finally:
        mcp_health._HEALTH.clear()


async def test_initialize_helpers_require_started():
    m = _Mixin()  # _manifest is None
    with pytest.raises(RuntimeError, match="not started"):
        m._initialize_registries()
    with pytest.raises(RuntimeError, match="not started"):
        await m._initialize_components(InstalledPackages(top_levels={}, editable_sources={}, distributions={}))


def test_start_imports_lifecycle_router_and_middleware_modules():
    # The lifecycle/routers/middlewares module loops each import their listed
    # packages (pointed at a neutral fixture package here).
    manifest = Manifest.model_validate(
        {
            "lifecycle_modules": ["tests.app._fixtures.neutral"],
            "routers_modules": ["tests.app._fixtures.neutral"],
            "middlewares_modules": ["tests.app._fixtures.neutral"],
            # "none" keeps this focused on the loop importing the listed module,
            # not the default set.
            "default_routers": "none",
        }
    )

    async def run():
        async with app.app_context(manifest):
            assert app._manifest is manifest

    asyncio.run(run())


_NESTED_PACKAGE_ROW = {"title": "nested", "module": "tests.app._fixtures.nested_tools"}
_NESTED_SUBMODULE_ROW = {"title": "nested-inner", "module": "tests.app._fixtures.nested_tools.inner"}


@pytest.mark.parametrize(
    "rows",
    [(_NESTED_PACKAGE_ROW, _NESTED_SUBMODULE_ROW), (_NESTED_SUBMODULE_ROW, _NESTED_PACKAGE_ROW)],
    ids=["package-first", "submodule-first"],
)
def test_a_package_row_and_its_submodules_row_import_the_submodule_once_per_pass(rows):
    # A second import of the submodule would register ``nested_greet`` twice and abort boot.
    manifest = Manifest.model_validate({"tools": list(rows)})

    async def run():
        async with app.app_context(manifest):
            assert "nested_greet" in await app.tools.get_tools()
            await reload_with(app, manifest)
            assert "nested_greet" in await app.tools.get_tools()

    asyncio.run(run())


_SIDE_EFFECT_PACKAGE = "tests.app._fixtures.side_effect_pkg"
_SIDE_EFFECT_CHILD = "tests.app._fixtures.side_effect_pkg.child"


@pytest.mark.parametrize(
    "rows",
    [(_SIDE_EFFECT_PACKAGE, _SIDE_EFFECT_CHILD), (_SIDE_EFFECT_CHILD, _SIDE_EFFECT_PACKAGE)],
    ids=["package-first", "submodule-first"],
)
def test_each_module_body_runs_once_per_pass_whichever_row_comes_first(rows):
    # The probe by the absolute name the package's modules resolve it under.
    counter_probe = importlib.import_module("tests.app._fixtures.counter_probe")
    for name in [name for name in sys.modules if name.startswith(_SIDE_EFFECT_PACKAGE)]:
        del sys.modules[name]
    manifest = Manifest.model_validate({"lifecycle_modules": list(rows)})

    def assert_one_run_each_and_the_tree_linked() -> None:
        assert sorted(counter_probe.MODULE_RUNS) == [
            "side_effect_pkg",
            "side_effect_pkg.child",
            "side_effect_pkg.sibling",
        ]
        package = sys.modules[_SIDE_EFFECT_PACKAGE]
        child = sys.modules[_SIDE_EFFECT_CHILD]
        assert package.child is child
        assert child.sibling is package.sibling
        counter_probe.MODULE_RUNS.clear()

    async def run():
        counter_probe.MODULE_RUNS.clear()
        async with app.app_context(manifest):
            assert_one_run_each_and_the_tree_linked()
            await reload_with(app, manifest)
            assert_one_run_each_and_the_tree_linked()

    asyncio.run(run())


def test_start_aborts_on_broken_additive_module():
    # An additive manifest module that fails to import aborts boot through the shared
    # abort seam, naming the module, its kind and the reason — the operator declared
    # it, so it cannot load is corrupt configuration, not a degradation to serve around.
    manifest = Manifest.model_validate({"lifecycle_modules": ["totally_bogus_pkg_xyz"]})

    with pytest.raises(CorePluginBootError, match="lifecycle plugin 'totally_bogus_pkg_xyz' failed to import"):
        _boot(manifest)


def test_start_aborts_on_broken_scalar_slot_module():
    # A scalar slot (backend/storage/monitoring) aborts boot on the same seam: the
    # server cannot run without it, and the typed error names the slot and the module.
    manifest = Manifest.model_validate({"monitoring_module": "totally_bogus_pkg_xyz"})

    with pytest.raises(CorePluginBootError, match="monitoring plugin 'totally_bogus_pkg_xyz' failed to import"):
        _boot(manifest)


def _imports_recorded(mp: pytest.MonkeyPatch) -> list[str]:
    """Every module the lifecycle imports from now on, in order; each import still runs."""
    real_import = lifecycle_module.import_package_modules
    imported: list[str] = []

    def _spy_import(module, *args, **kwargs):
        imported.append(module)
        return real_import(module, *args, **kwargs)

    mp.setattr(lifecycle_module, "import_package_modules", _spy_import)
    return imported


def _incompatible_module_compat(target: str):
    """A ``module_compat`` stub that rules ``target`` incompatible (a versioned reason)
    and everything else unknown — so ``target`` aborts the import pass before importing."""

    def _refuse(module, installed=None):
        if module == target:
            return CompatVerdict("incompatible", "needs tai42-contract <0.2, but 0.3.0 is running")
        return CompatVerdict("unknown", "no dist")

    return _refuse


def test_start_aborts_on_incompatible_additive_module_without_importing():
    # An incompatible verdict aborts boot BEFORE the import (importing an incompatible
    # plugin is exactly what misbehaves): the module's code never runs, and the typed
    # error carries the verdict text.
    manifest = Manifest.model_validate({"lifecycle_modules": ["tests.app._fixtures.lifecycle_reg"]})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mkt_compat, "module_compat", _incompatible_module_compat("tests.app._fixtures.lifecycle_reg"))
        imported = _imports_recorded(mp)
        with pytest.raises(
            CorePluginBootError,
            match=r"lifecycle plugin .* is incompatible.*needs tai42-contract <0\.2",
        ):
            _boot(manifest)
    assert "tests.app._fixtures.lifecycle_reg" not in imported


def test_start_aborts_on_incompatible_scalar_slot_without_importing():
    # An incompatible scalar slot aborts boot BEFORE the import, on the same seam, with
    # the typed error naming the slot and the verdict.
    manifest = Manifest.model_validate({"monitoring_module": "totally_bogus_pkg_xyz"})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mkt_compat, "module_compat", _incompatible_module_compat("totally_bogus_pkg_xyz"))
        imported = _imports_recorded(mp)
        with pytest.raises(
            CorePluginBootError,
            match=r"monitoring plugin 'totally_bogus_pkg_xyz' is incompatible.*needs tai42-contract <0\.2",
        ):
            _boot(manifest)
    assert "totally_bogus_pkg_xyz" not in imported


def test_start_aborts_on_broken_extensions_module():
    # A manifest extensions module that fails to import aborts boot before extension
    # validation runs, naming the module, its kind and the reason.
    manifest = Manifest.model_validate({"extensions_modules": ["totally_bogus_ext_pkg"]})

    with pytest.raises(CorePluginBootError, match="extensions plugin 'totally_bogus_ext_pkg' failed to import"):
        _boot(manifest)


def test_missing_requested_extension_aborts_boot():
    # With every extensions module imported, a tool requesting an extension no module
    # registers is genuine manifest misconfiguration: extension validation aborts loudly.
    manifest = Manifest.model_validate(
        {
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.app._fixtures.plain_tools",
                    "include": ["greet"],
                    "extensions": {"greet": [["phantom_ext"]]},
                }
            ],
        }
    )

    with pytest.raises(TaiValidationError, match="phantom_ext"):
        _boot(manifest)


def test_start_aborts_on_broken_tools_module():
    # A manifest tools module that fails to import aborts boot, naming the module, its
    # kind and the reason — its declared tools never load, and neither does the server.
    manifest = Manifest.model_validate(
        {
            "tools": [
                {"title": "fxt", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]},
                {"title": "broken", "module": "totally_bogus_tools_pkg", "include": ["phantom_tool"]},
            ]
        }
    )

    with pytest.raises(CorePluginBootError, match="tools plugin 'totally_bogus_tools_pkg' failed to import"):
        _boot(manifest)


def test_cross_owner_route_collision_keeps_its_type_through_the_seam():
    # A cross-owner route collision raised while a module registers is a resolvable DOMAIN
    # condition — the operator remaps the item's base and the marketplace remount reload
    # applies it — not an import/compat failure. The seam lets it keep its own type so those
    # callers can act on it; at boot, with no remount to follow, it still propagates and
    # aborts boot. Every OTHER import-time exception is wrapped as CorePluginBootError.
    from tai42_skeleton.app.route_registry import CrossOwnerRouteCollisionError

    manifest = Manifest.model_validate({"lifecycle_modules": ["tests.app._fixtures.neutral"]})

    def _collide(module, *args, **kwargs):
        raise CrossOwnerRouteCollisionError(
            "route GET /api/x (owner a) collides with GET /api/x (owner b) — "
            "one owner per route shape; remap the mount base to resolve"
        )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lifecycle_module, "import_package_modules", _collide)
        with pytest.raises(CrossOwnerRouteCollisionError, match="remap the mount base to resolve"):
            _boot(manifest)


def test_non_collision_registration_error_is_wrapped_as_boot_abort():
    # The contrast to the route-collision passthrough: any OTHER exception raised while a
    # manifest module imports/registers is a module that cannot load, so it is wrapped as
    # CorePluginBootError naming the module and its kind — the boot-abort seam.
    manifest = Manifest.model_validate({"lifecycle_modules": ["tests.app._fixtures.neutral"]})

    def _boom(module, *args, **kwargs):
        raise RuntimeError("registration blew up")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lifecycle_module, "import_package_modules", _boom)
        with pytest.raises(CorePluginBootError, match=r"lifecycle plugin .* failed to import: .*registration blew up"):
            _boot(manifest)


def test_start_refuses_incompatible_channel_plugin_before_reading_its_spec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    # A channel plugin built for another contract may package a spec this contract cannot
    # parse. Boot refuses it on its declared range before the route mount map reads that
    # spec, and without importing its package.
    site = tmp_path / "site"
    _chain_plugin.lay_out(
        site,
        spec_text=_chain_plugin.spec_yaml(migrations_component=None) + "future_key: 1\n",
        init_body="raise RuntimeError('the incompatible plugin package was imported')\n",
        requires_contract=">=999",
    )
    monkeypatch.syspath_prepend(str(site))
    importlib.invalidate_caches()
    manifest = Manifest.model_validate({"channel_modules": [_chain_plugin.TOOLS_MODULE]})

    with pytest.raises(
        CorePluginBootError,
        match=rf"channel plugin '{_chain_plugin.TOOLS_MODULE}' is incompatible.*"
        rf"{_chain_plugin.DIST} requires tai42-contract >=999",
    ):
        _boot(manifest)
    assert _chain_plugin.TOP_LEVEL not in sys.modules
