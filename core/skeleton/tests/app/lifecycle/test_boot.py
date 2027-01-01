"""``start()``/reload boot path: the registry-name snapshot, tool loading, cross-update
idempotence, connector registration at boot, and the kind-status startup summary."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import FleetOpApplied
from tai42_contract.template import TemplateEviction
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary
from tai42_kit.utils.data.jq_library_provider import JqLibraryProvider, bind_library_provider

from tai42_skeleton.app import kind_status as ks
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.lifecycle.errors import UnknownToolKindError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.monitoring.registry import reset_monitoring

from ..._fakes.app_storage import install_app_storage
from ..._fakes.memory_storage import InMemoryTextStorage
from ..._fakes.refused_settings import RefusingStorage, refused_value
from .._fixtures.hook_calls import CALLS
from .._fixtures.reload import reload_with
from ._doubles import _Mixin

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from tai42_skeleton.template import ResourceManager

_BOOT_LOGGER = "tai42_skeleton.app.lifecycle.boot"


async def test_registry_names_on_empty_server():
    m = _Mixin()
    assert (await m._registry_names())["tool"] == set()


async def test_registry_names_raises_when_list_tools_fails():
    # A failing list_tools() must propagate to the awaiting caller — never
    # leave the caller blocked.
    m = _Mixin()
    assert m._scaffold_core is not None
    m._scaffold_core._fast_mcp = cast(
        "FastMCP",
        MagicMock(
            list_tools=AsyncMock(side_effect=RuntimeError("list_tools boom")),
            list_prompts=AsyncMock(return_value=[]),
            list_resources=AsyncMock(return_value=[]),
        ),
    )
    with pytest.raises(RuntimeError, match="list_tools boom"):
        await m._registry_names()


def test_start_is_a_coroutine_the_lifespan_awaits_on_its_serving_loop(monkeypatch):
    # The boot runs on the one loop that serves: ``start`` is a coroutine, and
    # ``app_context`` awaits it on the loop it then serves from.
    from tai42_skeleton.app.lifecycle.boot import BootMixin

    assert inspect.iscoroutinefunction(BootMixin.start)
    original = BootMixin.start
    seen: dict[str, object] = {}

    async def recording_start(self, manifest):
        seen["loop"] = asyncio.get_running_loop()
        return await original(self, manifest)

    monkeypatch.setattr(BootMixin, "start", recording_start)

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            seen["serving"] = app.serving_loop()

    asyncio.run(run())
    assert seen["loop"] is seen["serving"]


def test_start_binds_global_handle_and_loads_tools():
    manifest = Manifest.model_validate(
        {"tools": [{"title": "fxt", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]}]}
    )

    async def run():
        async with app.app_context(manifest):
            # start() claims the global handle, binding it to this app impl.
            assert object.__getattribute__(tai42_app, "_impl") is app
            tools = await app.tools.get_tools()
            assert "greet" in tools

    asyncio.run(run())


class _ProbeProvider:
    """A stand-in bound for a moment to read which provider it replaced."""

    async def view_of(self, owner: str | None) -> JqLibrary:
        return NO_LIBRARY

    def note_reads(self, files: Iterable[str]) -> None:
        """Nothing is recorded."""


def _library_provider() -> JqLibraryProvider:
    """The provider the kit asks for the jq library right now."""
    current = bind_library_provider(_ProbeProvider())
    bind_library_provider(current)
    return current


def test_only_a_started_app_is_the_jq_library_provider():
    from tai42_skeleton.app.server import TaiMCP

    before = _library_provider()
    throwaway = TaiMCP(name="built-not-started")
    assert _library_provider() is before

    async def run() -> None:
        async with throwaway.app_context(Manifest.model_validate({})):
            assert _library_provider() is throwaway._jq_library

    try:
        with tai42_app.bound(None):
            asyncio.run(run())
    finally:
        bind_library_provider(before)


def test_start_clears_cached_resource_manager():
    # A reload re-imports the storage module and rebuilds the storage provider;
    # start() must drop the cached resource manager so it cannot keep rendering
    # against (and pinning open) the previous provider.
    async def run():
        app._resource_manager_cache = cast("ResourceManager", "stale")
        async with app.app_context(Manifest.model_validate({})):
            assert app._resource_manager_cache is None

    asyncio.run(run())


def test_reload_starts_from_a_cold_template_cache():
    # Fleet-reload parity for the compiled-template cache: a config reload rebuilds the
    # resource manager (start() drops the cache), so its compiled-template cache starts
    # cold on every worker that applies the reload — a stale compilation never outlives
    # the config it was rendered under. The per-key ``evict_template`` broadcast covers a
    # single upload; a full reload cold-starts the whole cache through this same reset,
    # so no separate reload hook is registered (that would clear a manager about to be
    # discarded).
    manifest = Manifest.model_validate({})

    async def run():
        async with app.app_context(manifest):
            warm = app.storage.resource_manager  # builds + caches a manager
            assert app._resource_manager_cache is warm
            await reload_with(app, manifest)
            # The reload dropped the cache; the next access builds a fresh, cold manager.
            assert app._resource_manager_cache is None
            assert app.storage.resource_manager is not warm

    asyncio.run(run())


def test_module_handlers_and_middleware_idempotent_across_update():
    # A lifecycle module registers a startup/shutdown handler + a middleware on
    # import. Each start()/update() re-imports it and re-fires the decorators;
    # a rebuild must keep the counts at exactly one, never
    # 1->2->3 (which would re-run shutdowns N+1 times and duplicate middleware).
    manifest = Manifest.model_validate({"lifecycle_modules": ["tests.app._fixtures.lifecycle_reg"]})

    def _counts() -> tuple[int, int, int]:
        startups = sum(1 for k in app._startup_handlers if k.endswith(".startup_marker"))
        shutdowns = sum(1 for k in app._shutdown_handlers if k.endswith(".shutdown_marker"))
        middlewares = sum(
            1 for mw in app._http_surface._middlewares if getattr(mw.cls, "__name__", None) == "MarkerMiddleware"
        )
        return startups, shutdowns, middlewares

    async def run():
        async with app.app_context(manifest):
            assert _counts() == (1, 1, 1)
            for _ in range(3):
                await reload_with(app, manifest)
                assert _counts() == (1, 1, 1)

    asyncio.run(run())


@pytest.mark.parametrize("modules", [["every_hook"], ["imports_every_hook", "every_hook"]])
def test_a_module_taken_out_of_the_manifest_takes_no_part_in_later_reloads(modules):
    with_module = Manifest.model_validate({"lifecycle_modules": [f"tests.app._fixtures.{name}" for name in modules]})
    refused = Manifest.model_validate({"storage_module": "totally_bogus_pkg_xyz"})
    empty = Manifest.model_validate({})

    async def acts() -> None:
        await app._run_fleet_op_applied_handlers(FleetOpApplied(op="some_op", effects=frozenset(), budget=1.0))
        app._fire_template_evicted(TemplateEviction(path="some/template"))
        await app._run_tool_reload("fixture_kind", "reload", "some_tool")

    async def run():
        async with app.app_context(with_module):
            CALLS.clear()
            await reload_with(app, with_module)
            assert CALLS == ["startup", "reload", "post_swap"]

            with pytest.raises(CorePluginBootError):
                await reload_with(app, refused)
            CALLS.clear()
            await acts()
            assert CALLS == ["fleet_op_applied", "template_evicted", "reload"]

            CALLS.clear()
            await reload_with(app, empty)
            with pytest.raises(UnknownToolKindError, match="fixture_kind"):
                await acts()
            assert CALLS == []

    asyncio.run(run())


def test_update_drops_old_tools_and_reruns_reload_handlers():
    base = Manifest.model_validate(
        {"tools": [{"title": "fxt", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]}]}
    )
    empty = Manifest.model_validate({})
    reloaded: list[bool] = []

    async def run():
        async with app.app_context(base):

            @app.lifecycle.on_reload
            def _mark():
                reloaded.append(True)

            assert "greet" in await app.tools.get_tools()
            await reload_with(app, empty)
            # The greet tool is gone after re-init to an empty manifest.
            assert "greet" not in await app.tools.get_tools()
            # The reload handler ran during update().
            assert reloaded

    asyncio.run(run())


def test_failed_update_leaves_previous_tool_set_live():
    # A reload to a manifest whose SCALAR slot is broken must fail loudly (the
    # server cannot run without it), but the
    # worker's previous tool surface is restored (re-added) rather than left
    # empty — a bad module bricks nothing.
    base = Manifest.model_validate(
        {"tools": [{"title": "fxt", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]}]}
    )
    broken = Manifest.model_validate({"storage_module": "totally_bogus_pkg_xyz"})

    async def run():
        async with app.app_context(base):
            assert "greet" in await app.tools.get_tools()
            with pytest.raises(CorePluginBootError, match="totally_bogus_pkg_xyz"):
                await reload_with(app, broken)
            # The previous tool surface is restored after the failed reload.
            assert "greet" in await app.tools.get_tools()

    asyncio.run(run())


def test_reload_with_connector_plugin_is_reload_safe():
    # A manifest carrying a connector plugin module: start() imports it, running
    # register_connector(...). update() re-imports the same module — without the
    # start()-time registry reset the duplicate guard would crash the reload.
    from tai42_skeleton.connectors.providers import registry as conn_registry

    connector_id = "fixture_conn"
    manifest = Manifest.model_validate({"lifecycle_modules": ["tests.app._fixtures.connector_plugin"]})

    async def run():
        async with app.app_context(manifest):
            assert conn_registry.get_connector(connector_id).descriptor.id == connector_id
            # Reload re-imports the plugin; the registry reset makes the repeated
            # register_connector(...) safe instead of a duplicate-id crash.
            await reload_with(app, manifest)
            assert conn_registry.get_connector(connector_id).descriptor.id == connector_id

    with conn_registry.registrations_fresh():
        asyncio.run(run())


def _oauth_descriptor(connector_id: str = "acme"):
    """An installed connector with an http ``oauth`` way, for the manifest ``connectors`` boot/reload
    tests — synthetic, not a shipped connector."""
    from tai42_contract.connectors.installed import InstalledConnector
    from tai42_contract.connectors.providers import (
        ConnectorDescriptor,
        ConnectorWay,
        McpServerDescriptor,
        OAuthEndpoints,
        OAuthSignIn,
        SubServiceDescriptor,
        WayCredential,
    )

    sign_in = OAuthSignIn(
        endpoints=OAuthEndpoints(authorize="https://acme.test/authorize", token="https://acme.test/token"),
        issuer="https://acme.test",
    )
    return InstalledConnector(
        item=connector_id,
        plugin=connector_id,
        display_name="Acme",
        connector=ConnectorDescriptor(
            id=connector_id,
            category="productivity",
            ways=[ConnectorWay(id="signin", label="Sign in", credential=WayCredential(kind="oauth", oauth=sign_in))],
            sub_services={
                "mail": SubServiceDescriptor(
                    id="mail",
                    display_name="Mail",
                    scopes=["mail.read"],
                    mcp_server=McpServerDescriptor(type="http", url="https://acme.test/mcp/mail"),
                ),
            },
        ),
    )


def test_manifest_connectors_registered_at_boot():
    # A manifest ``connectors`` entry is registered during boot through the
    # ``tai42_app.connectors.register_connector`` facet — no import side effect —
    # so the committed catalog lists it once the app context is up.
    from tai42_skeleton.connectors.providers import registry as conn_registry

    manifest = Manifest.model_validate({"connectors": [_oauth_descriptor("iota").model_dump(mode="json")]})

    async def run():
        async with app.app_context(manifest):
            assert conn_registry.get_connector("iota").descriptor.id == "iota"
            assert "iota" in {entry.descriptor.id for entry in conn_registry.list_connectors()}

    with conn_registry.registrations_fresh():
        asyncio.run(run())


def test_reload_dropping_connector_unregisters_it():
    # The registration runs off the manifest each (re)load: a reload to a manifest
    # without the connector leaves the dropped connector unresolvable, never lingering.
    from tai42_skeleton.connectors.providers import registry as conn_registry

    with_conn = Manifest.model_validate({"connectors": [_oauth_descriptor("iota").model_dump(mode="json")]})
    empty = Manifest.model_validate({})

    async def run():
        async with app.app_context(with_conn):
            assert conn_registry.get_connector("iota").descriptor.id == "iota"
            await reload_with(app, empty)
            with pytest.raises(KeyError):
                conn_registry.get_connector("iota")

    with conn_registry.registrations_fresh():
        asyncio.run(run())


def test_duplicate_connector_ids_fail_boot():
    # The manifest validator rejects duplicate ids for a hand-written manifest;
    # bypass it (model_construct) to prove the boot-time registration loop is itself
    # a loud guard — a duplicate id across entries aborts boot loudly.
    from tai42_skeleton.connectors.providers import registry as conn_registry

    manifest = Manifest.model_construct(connectors=[_oauth_descriptor("iota"), _oauth_descriptor("iota")])

    async def run():
        async with app.app_context(manifest):
            pass  # pragma: no cover — boot aborts before the body runs

    with conn_registry.registrations_fresh(), pytest.raises(ValueError, match="already registered"):
        asyncio.run(run())


def test_manifest_rejects_duplicate_connector_ids_on_validate():
    # Hand-written manifest door: two connectors sharing an id are rejected loudly
    # at validation, naming the duplicate id.
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="duplicate connector id 'iota'"):
        Manifest.model_validate(
            {
                "connectors": [
                    _oauth_descriptor("iota").model_dump(mode="json"),
                    _oauth_descriptor("iota").model_dump(mode="json"),
                ]
            }
        )


def test_start_logs_kind_summary_and_warns_once_on_noop_monitoring(monkeypatch, caplog):
    # A real boot must render the [kinds] summary and, with NoOp monitoring as the
    # active recorder, fire the once-per-process warning exactly once — the manual
    # smoke path made load-bearing. Reset the once-per-process guard and force the
    # monitoring registry back to its NoOp default so the boot sees "not configured".
    monkeypatch.setattr(ks, "_NOOP_WARNED", False)
    reset_monitoring()

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            pass

    with caplog.at_level(logging.INFO, logger=_BOOT_LOGGER):
        asyncio.run(run())

    messages = [r.getMessage() for r in caplog.records if r.name == _BOOT_LOGGER]
    assert "[kinds]" in messages
    assert any("monitoring: default" in m for m in messages)
    noop_warnings = [r for r in caplog.records if "monitoring: OFF" in r.getMessage()]
    assert len(noop_warnings) == 1


def test_start_without_the_connectors_key_says_so_and_boots(monkeypatch, caplog):
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "pw")
    monkeypatch.delenv("CONNECTORS_KEK", raising=False)
    booted: list[bool] = []

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            booted.append(True)

    with caplog.at_level(logging.INFO, logger=_BOOT_LOGGER):
        asyncio.run(run())

    assert booted == [True]
    messages = [r.getMessage() for r in caplog.records if r.name == _BOOT_LOGGER]
    assert [m for m in messages if "connectors:" in m] == [
        "\t. connectors: off — CONNECTORS_KEK not configured, nothing can be connected, 0 connector(s)"
    ]


class _UnsetStorage(InMemoryTextStorage):
    """A registered storage provider whose settings are not set."""

    def missing_settings(self) -> tuple[str, ...]:
        return ("A_VAR", "B_VAR")


@pytest.mark.parametrize(
    ("storage", "words"),
    [
        pytest.param(_UnsetStorage(), "A_VAR, B_VAR not configured", id="unset"),
        pytest.param(
            RefusingStorage(refused_value()), "cannot read its settings: create_dirs: bool_parsing", id="refused"
        ),
    ],
)
def test_start_with_a_storage_that_lacks_its_settings_says_so_and_boots(monkeypatch, caplog, storage, words):
    install_app_storage(monkeypatch, storage)
    booted: list[bool] = []

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            booted.append(True)

    with caplog.at_level(logging.INFO, logger=_BOOT_LOGGER):
        asyncio.run(run())

    assert booted == [True]
    messages = [r.getMessage() for r in caplog.records if r.name == _BOOT_LOGGER]
    assert [m for m in messages if "storage:" in m] == [
        f"\t. storage: off ({type(storage).__module__}) — {type(storage).__qualname__}: {words}"
    ]


@pytest.mark.usefixtures("files_extra_missing")
def test_start_without_the_files_extra_logs_the_files_row_off_and_boots(caplog):
    booted: list[bool] = []

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            booted.append(True)

    with caplog.at_level(logging.INFO, logger=_BOOT_LOGGER):
        asyncio.run(run())

    assert booted == [True]
    messages = [r.getMessage() for r in caplog.records if r.name == _BOOT_LOGGER]
    assert any(
        m.strip()
        == ". files: off — tai42-skeleton 'files' resource loading requires the 'files' optional dependencies "
        "(magika, pandas, langchain-community, pypdf, docx2txt, openpyxl, tabulate, beautifulsoup4, python-pptx, "
        "striprtf, odfpy, ebooklib). Install them with: pip install 'tai42-skeleton[files]'"
        for m in messages
    ), messages


def test_start_fails_when_kind_status_collector_raises(monkeypatch):
    # A collector exception during the startup summary must fail the boot loudly,
    # never a silently degraded server with a missing table.
    def _boom():
        raise RuntimeError("collector exploded")

    monkeypatch.setattr("tai42_skeleton.app.lifecycle.boot.collect_kind_status", _boom)

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            pass  # pragma: no cover — start() fails before the body runs

    with pytest.raises(RuntimeError, match="collector exploded"):
        asyncio.run(run())


def test_boot_refuses_a_registered_accounts_provider_while_access_control_is_off(monkeypatch):
    # The fixture module registers an accounts provider at import; with the gate off no
    # provider is ever instantiated, so its sessions and routes would serve a broken door.
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    reset_all_settings()
    manifest = Manifest.model_validate({"lifecycle_modules": ["tests.app._fixtures.accounts_reg"]})

    async def run():
        async with app.app_context(manifest):
            pass  # pragma: no cover — the startup check refuses before the body runs

    try:
        with pytest.raises(RuntimeError, match=r"fixture-accounts.*ACCESS_CONTROL_ENABLE=true"):
            asyncio.run(run())
    finally:
        reset_all_settings()
