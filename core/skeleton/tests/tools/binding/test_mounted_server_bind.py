"""A connector's mounted server through the binder: its boot, its reload, its re-probe, its re-mount, its rows
and its listing inside a connection's act.

The app boots with one installed connector and no server reachable: a request to a server is recorded and
answered by the test. The stored settings, kept listings and the connection are in memory.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import mcp.types
import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.connectors.providers import ConfigFieldSpec, McpServerDescriptor
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_contract.tools import RetryLevel
from tai42_kit.clients import client_ctx
from tai42_kit.time_testing import WAIT_TIMEOUT_S

import tai42_skeleton.connectors.managed_listing as listing_module
from tai42_skeleton.app.applied_env import applied_env_keys
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.lifecycle import component_import, mcp_probe, mcp_reload
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.connectors import entry_settings
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.manifest_patch import apply_provides, remove_provides
from tai42_skeleton.tools import mcp_start
from tai42_skeleton.tools.binding import call_connection
from tai42_skeleton.tools.mcp_start import McpStartPending, StartId

from ..._fakes.resolved_connection import resolved_connection
from ...app.lifecycle._doubles import _cfg
from ...app.lifecycle._stdio_servers import end_every_bounded_connect, stdio_servers_in
from ...connectors.conftest import CID, form_descriptor, form_way, installed
from ...connectors.custom._records import custom_record
from ...marketplace._specs import connector_item, make_spec


def _tools(*names: str) -> list[mcp.types.Tool]:
    return [mcp.types.Tool(name=name, inputSchema={"type": "object", "properties": {}}) for name in names]


class _Held:
    """A server's answer that arrives once ``release`` is set; ``asked`` is set by the request that waits for it."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.asked = asyncio.Event()
        self.release = asyncio.Event()


class _Deployment:
    """The store of the mounted servers, and the servers' answers by title (an exception is raised)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.settings: dict[str, MountedServerSettings] = {}
        self.kept: dict[str, list[mcp.types.Tool]] = {}
        self.listed_at = datetime(2026, 1, 1, tzinfo=UTC)
        self.answers: dict[str, Any] = {}
        self.asked: list[str] = []

        async def read_settings(connector_id: str | None = None) -> list[MountedServerSettings]:
            return [row for row in self.settings.values() if connector_id in (None, row.connector_id)]

        async def read_kept(title: str) -> KeptListing | None:
            tools = self.kept.get(title)
            return None if tools is None else KeptListing(title, "acme", tools, self.listed_at)

        async def read_all() -> list[KeptListing]:
            return [
                KeptListing(title, "acme" if title.startswith("acme") else title, tools, self.listed_at)
                for title, tools in self.kept.items()
            ]

        async def read_connectors(connector_id: str) -> list[KeptListing]:
            return [kept for kept in await read_all() if kept.connector_id == connector_id]

        async def keep(title: str, connector_id: str, tools: list[mcp.types.Tool]) -> KeptListing:
            self.kept[title] = tools
            return KeptListing(title, connector_id, tools, datetime.now(UTC))

        for module in (component_import, listing_module, mcp_probe, mcp_reload):
            monkeypatch.setattr(module, "listing_store_configured", lambda: True)
        for module in (listing_module, mcp_probe):
            monkeypatch.setattr(module, "read_kept_listing", read_kept)
        monkeypatch.setattr(component_import, "read_all_listings", read_all)
        monkeypatch.setattr(component_import, "read_connector_listings", read_connectors)
        monkeypatch.setattr(component_import, "read_mounted_settings", read_settings)
        monkeypatch.setattr(listing_module, "keep_listing", keep)
        monkeypatch.setattr(app.clients, "client_ctx", self._client)

    @asynccontextmanager
    async def _client(self, _client_cls: Any, **kwargs: Any):
        title = kwargs["config"]["title"]
        self.asked.append(title)
        answer = self.answers.get(title, TimeoutError("down"))

        class _Client:
            async def list_tools(self) -> list[mcp.types.Tool]:
                listed = answer
                if isinstance(answer, _Held):
                    answer.asked.set()
                    await asyncio.wait_for(answer.release.wait(), WAIT_TIMEOUT_S)
                    listed = answer.answer
                if isinstance(listed, BaseException):
                    raise listed
                return listed

        yield _Client()

    def set(self, sub_service: str = "mail", **settings: Any) -> None:
        self.settings[sub_service] = MountedServerSettings(connector_id="acme", sub_service=sub_service, **settings)


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Deployment]:
    with registry.registrations_fresh():
        yield _Deployment(monkeypatch)


def _manifest(*sub_services: str, launch: McpServerDescriptor | None = None, **sections: Any) -> Manifest:
    descriptor = form_descriptor("acme", *(sub_services or ("mail",)))
    if launch is not None:
        for sub_service in descriptor.sub_services.values():
            sub_service.mcp_server = launch
        descriptor.ways = [form_way([ConfigFieldSpec(key="token", label="Token", target="env")])]
    return Manifest.model_validate({"connectors": [installed(descriptor).model_dump(mode="json")], **sections})


EXTENSIONS: dict[str, Any] = {"extensions_modules": ["tests.app._fixtures.pause_extensions"]}


def _serving(manifest: Manifest, check: Callable[[], Awaitable[None]]) -> None:
    async def run() -> None:
        async with app.app_context(manifest):
            await check()

    asyncio.run(run())


async def _gated(body: Callable[[], Awaitable[Any]]) -> Any:
    return await reload_gate.run(body, reimports=False)


def _bound(title: str = "acme") -> set[str]:
    return set(app._mcp_bound_tools.get(title, set()))


def test_a_start_binds_a_kept_listing_with_its_settings_and_no_request(deployment):
    deployment.kept["acme"] = _tools("send", "Read-All", "drop")
    deployment.set(exclude=["drop"], extensions={"send": [["plainwrap"]]})

    async def check() -> None:
        assert _bound() == {"acme__send", "acme__send_plainwrap", "acme__read_all"}
        assert app._tool_binding.name_holder("acme__send") == "connector acme"
        assert app._failed_mcps == {}
        assert deployment.asked == []

    _serving(_manifest(**EXTENSIONS), check)


def test_a_server_serves_its_tools_under_its_connectors_name_and_is_known_by_its_title(deployment, monkeypatch):
    deployment.kept["acme"] = _tools("send")
    listed = registry.list_installed_connectors_staged
    monkeypatch.setattr(
        component_import,
        "list_installed_connectors_staged",
        lambda: [replace(entry, name="notes") for entry in listed()],
    )

    async def check() -> None:
        assert _bound() == {"notes__send"}
        (row,) = await app.admin.advertised_mcp_tools("acme")
        assert (row["name"], row["bound"], row["unbound_reason"]) == ("notes__send", True, None)
        assert (await _gated(lambda: app.admin.reload_mcp("acme")))["tools"] == ["notes__send"]

    _serving(_manifest(), check)


@pytest.mark.usefixtures("door_context", "as_the_platform")
def test_a_call_of_a_servers_tool_acts_by_the_servers_connector(deployment, monkeypatch):
    deployment.kept["acme"] = _tools("send")
    listed = registry.list_installed_connectors_staged
    monkeypatch.setattr(
        component_import,
        "list_installed_connectors_staged",
        lambda: [replace(entry, name="notes") for entry in listed()],
    )
    asked: list[str] = []

    async def resolve(connector_id: str, *_args: Any, **_admitted: Any) -> Any:
        asked.append(connector_id)
        raise ConnectionRefusedByResolverError("you hold no connection")

    monkeypatch.setattr(call_connection, "resolve_connection", resolve)

    async def check() -> None:
        with pytest.raises(ConnectionRefusedByResolverError, match="you hold no connection"):
            await app.tools.run_tool("notes__send", {}, retry=RetryLevel.NEVER)
        assert asked == ["acme"]

    _serving(_manifest(), check)


def test_a_servers_own_schema_depth_decides_which_tools_bind(deployment):
    deep: dict[str, Any] = {"type": "string"}
    for _ in range(4):
        deep = {"type": "object", "properties": {"inner": deep}}
    deployment.kept["acme"] = [mcp.types.Tool(name="deep", inputSchema=deep), *_tools("send")]

    async def check() -> None:
        assert _bound() == {"acme__deep", "acme__send"}
        deployment.set(schema_max_depth=2)
        await _gated(lambda: app._remount_connector("acme"))
        assert _bound() == {"acme__send"}

    _serving(_manifest(), check)


def test_the_manifests_entries_bind_before_the_connectors_servers(deployment):
    deployment.kept["acme"] = _tools("send")

    async def check() -> None:
        assert list(app._mcp_bound_tools) == ["svc", "acme"]

    deployment.answers["svc"] = _tools("ping")
    _serving(_manifest(mcp=[_cfg("svc").model_dump()]), check)


def test_a_failed_server_is_tried_again_and_is_then_held_with_its_listing(deployment):
    async def check() -> None:
        assert app._failed_mcps["acme"]["category"] == "unreachable"
        deployment.answers["acme"] = _tools("send")
        assert [row["status"] for row in await _gated(app.admin.reload_failed_mcps)] == ["ok"]
        assert _bound() == {"acme__send"}
        assert app._mounted_servers["acme"].kept_tools == deployment.kept["acme"]

    _serving(_manifest(), check)


def test_a_re_probe_binds_a_failed_server(deployment):
    async def check() -> None:
        deployment.answers["acme"] = _tools("send")
        snapshot = app._reprobe_snapshot(["acme"], app._server_configs())
        results, still_failed = await app._probe_and_apply_failed(snapshot)
        assert ([row["status"] for row in results], still_failed) == (["ok"], set())
        assert _bound() == {"acme__send"}

    _serving(_manifest(), check)


def test_an_acts_listing_binds_here_from_the_store_and_the_held_server_carries_it(deployment):
    deployment.kept["acme"] = _tools("send")

    async def check() -> None:
        deployment.kept["acme"] = _tools("send", "read")
        assert [row["status"] for row in await _gated(lambda: app.admin.bind_listed_mcps(["acme"]))] == ["ok"]
        assert _bound() == {"acme__send", "acme__read"}
        assert app._mounted_servers["acme"].kept_tools == deployment.kept["acme"]
        assert deployment.asked == []

    _serving(_manifest(), check)


def test_a_re_mount_follows_the_stored_settings(deployment):
    deployment.kept["acme"] = _tools("send", "read")
    deployment.set(extensions={"send": [["plainwrap"]]})

    async def check() -> None:
        deployment.set(exclude=["read"])
        await _gated(lambda: app._remount_connector("acme"))
        assert _bound() == {"acme__send"}
        deployment.set(extensions={"read": [["plainwrap"]]})
        await _gated(lambda: app._remount_connector("acme"))
        assert _bound() == {"acme__send", "acme__read", "acme__read_plainwrap"}
        assert deployment.asked == []

    _serving(_manifest(**EXTENSIONS), check)


@pytest.fixture
def nothing_else_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored settings are those the process applied, and no manifest is stored."""

    def read_manifest() -> dict[str, Any]:
        raise FileNotFoundError("no stored manifest")

    def read_env() -> dict[str, str]:
        return {key: os.environ[key] for key in applied_env_keys()}

    monkeypatch.setattr(app, "_config_manager", SimpleNamespace(read_env=read_env, read_manifest=read_manifest))


def _change_the_settings(deployment: _Deployment) -> None:
    deployment.set(exclude=["read"])


def _keep_another_listing(deployment: _Deployment) -> None:
    deployment.kept["acme"] = _tools("send")


@pytest.mark.usefixtures("nothing_else_stored")
@pytest.mark.parametrize("change", [_change_the_settings, _keep_another_listing])
def test_a_servers_stored_change_reads_as_one_until_the_fleet_op_re_mounts_it(deployment, change):
    deployment.kept["acme"] = _tools("send", "read")

    async def check() -> None:
        assert await app._stored_config_changed() is False
        change(deployment)
        assert await app._stored_config_changed() is True
        rows = await app._apply_bus_op({"op": "connector_changed", "connector_id": "acme"}, deadline=1e9)
        assert [(row["title"], row["status"]) for row in rows] == [("acme", "ok")]
        assert _bound() == {"acme__send"}
        assert await app._stored_config_changed() is False
        assert deployment.asked == []

    _serving(_manifest(), check)


@pytest.mark.usefixtures("nothing_else_stored")
def test_a_server_first_listed_by_the_start_reads_as_unchanged(deployment):
    deployment.answers["acme"] = _tools("send")

    async def check() -> None:
        assert _bound() == {"acme__send"}
        assert await app._stored_config_changed() is False

    _serving(_manifest(), check)


def test_a_re_mount_mounts_a_new_connector_and_unmounts_one_that_is_gone(deployment):
    deployment.kept["notes"] = _tools("write")

    async def check() -> None:
        registry.register_connector(installed(form_descriptor("notes", "main")))
        await _gated(lambda: app._remount_connector("notes"))
        assert _bound("notes") == {"notes__write"}
        registry._GENERATION.write_target().pop("notes")
        await _gated(lambda: app._remount_connector("notes"))
        assert "notes" not in app._mounted_servers
        assert "notes" not in app._mcp_bound_tools
        assert app._tool_binding.name_holder("notes__write") is None

    _serving(Manifest.model_validate({}), check)


@pytest.mark.usefixtures("nothing_else_stored")
def test_a_custom_record_is_served_from_the_start_and_follows_its_own_change(deployment, monkeypatch):
    by_url = {"type": "mcp-url", "definition": {"url": "https://relay.test/mcp"}, "credential": {"kind": "none"}}
    relay = "relay_0a1b2c3d"
    records = [custom_record(**by_url), custom_record(connector_id="gone_0a1b2c3d", type="gone")]

    async def every() -> list[CustomConnectorRecord]:
        return list(records)

    async def one(connector_id: str) -> CustomConnectorRecord | None:
        return next((record for record in records if record.connector_id == connector_id), None)

    monkeypatch.setattr(component_import, "list_custom_connectors", every)
    monkeypatch.setattr(component_import, "read_custom_connector", one)
    deployment.kept["acme"] = _tools("send")
    deployment.kept[relay] = _tools("send")

    async def changed() -> None:
        assert await app._stored_config_changed() is True
        rows = await app._apply_bus_op({"op": "connector_changed", "connector_id": relay}, deadline=1e9)
        assert [row["status"] for row in rows] == ["ok"] * len(rows)
        assert await app._stored_config_changed() is False

    async def check() -> None:
        assert (_bound(), _bound(relay)) == ({"acme__send"}, {"relay__send"})
        assert registry.get_connector(relay).name == "relay"
        assert await app._stored_config_changed() is False

        records[0] = custom_record(**by_url, name="status")
        await changed()
        assert (_bound(relay), registry.get_connector(relay).name) == ({"status__send"}, "status")

        del records[0]
        await changed()
        assert relay not in app._mounted_servers
        assert relay not in {entry.descriptor.id for entry in registry.list_connectors()}
        assert _bound() == {"acme__send"}

    _serving(_manifest(), check)


def test_a_reload_mounts_an_installed_items_connector_and_unmounts_an_uninstalled_ones(deployment, monkeypatch):
    spec = make_spec(package=None, contract=None, provides=[connector_item("acme")])
    document: dict[str, Any] = {}
    monkeypatch.setattr(app.config.config_manager, "read_env", dict)
    monkeypatch.setattr(app.config.config_manager, "read_manifest", lambda: copy.deepcopy(document))
    deployment.answers["acme"] = _tools("send")

    async def check() -> None:
        assert _bound() == set()
        apply_provides(document, spec)
        await reload_gate.run(app.admin.reload_config, reimports=True)
        assert _bound() == {"acme__send"}
        assert deployment.asked == ["acme"]
        remove_provides(document, spec)
        await reload_gate.run(app.admin.reload_config, reimports=True)
        assert _bound() == set()
        assert app._mounted_servers == {}

    _serving(Manifest.model_validate({}), check)


def test_one_servers_failed_bind_leaves_the_connectors_other_server_bound(deployment, monkeypatch):
    deployment.kept.update({"acme_mail": _tools("send"), "acme_files": _tools("open")})

    async def check() -> None:
        bind = app._mcp_tools

        def failing(config: Any, tools: Any) -> None:
            if config.title == "acme_mail":
                raise RuntimeError("the bind failed")
            bind(config, tools)

        monkeypatch.setattr(app, "_mcp_tools", failing)
        results = await _gated(lambda: app._remount_connector("acme"))
        assert {row["title"]: row["status"] for row in results} == {"acme_mail": "error", "acme_files": "ok"}
        assert app._failed_mcps["acme_mail"]["message"] == "the bind failed"

    _serving(_manifest("mail", "files"), check)


COMMAND_SERVER = McpServerDescriptor(type="sandbox", command="uvx", args=["acme-mcp"])


def test_a_command_server_binds_from_its_kept_listing_at_every_door_and_is_never_asked(deployment):
    deployment.kept["acme"] = _tools("send")

    async def check() -> None:
        assert _bound() == {"acme__send"}
        assert app.admin.list_failed_mcps() == []
        assert (await _gated(lambda: app.admin.reload_mcp("acme")))["status"] == "ok"
        assert _bound() == {"acme__send"}
        assert [row["name"] for row in await app.admin.advertised_mcp_tools("acme")] == ["acme__send"]
        assert deployment.asked == []

    _serving(_manifest(launch=COMMAND_SERVER), check)


@pytest.fixture
def evicted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The titles whose pooled sessions and processes were ended, in order."""
    titles: list[str] = []

    async def evict(title: str, _client: object) -> None:
        titles.append(title)

    monkeypatch.setattr(mcp_reload, "evict_pooled_sessions", evict)
    return titles


async def _re_mounted() -> Any:
    return await app._remount_connector("acme")


async def _bound_after_an_act() -> Any:
    return await app.admin.bind_listed_mcps(["acme"])


async def _reloaded() -> Any:
    return [await app.admin.reload_mcp("acme")]


async def _tried_again_once_failed() -> Any:
    app._record_failed_mcp(app._server_configs()["acme"], RuntimeError("down"))
    return await app.admin.reload_failed_mcps()


@pytest.mark.parametrize("bind", [_re_mounted, _bound_after_an_act, _reloaded, _tried_again_once_failed])
def test_a_command_servers_processes_stand_through_a_bind_from_the_listing_it_was_bound_from(deployment, evicted, bind):
    deployment.kept["acme"] = _tools("send")

    async def check() -> None:
        assert [row["status"] for row in await _gated(bind)] == ["ok"]
        assert (_bound(), evicted) == ({"acme__send"}, [])

    _serving(_manifest(launch=COMMAND_SERVER), check)


@pytest.mark.parametrize("bind", [_re_mounted, _bound_after_an_act, _reloaded])
def test_a_command_servers_processes_end_once_at_the_bind_that_follows_a_listing(deployment, evicted, bind):
    deployment.kept["acme"] = _tools("send")

    async def check() -> None:
        # The listing taken anew says the same: the server listed can be another all the same.
        deployment.listed_at += timedelta(seconds=1)
        await _gated(bind)
        assert evicted == ["acme"]
        await _gated(bind)
        assert evicted == ["acme"]

    _serving(_manifest(launch=COMMAND_SERVER), check)


def test_a_command_servers_processes_end_with_the_server(deployment, evicted):
    deployment.kept["acme"] = _tools("send")

    async def check() -> None:
        registry._GENERATION.write_target().pop("acme")
        await _gated(_re_mounted)
        assert (_bound(), evicted) == (set(), ["acme"])

    _serving(_manifest(launch=COMMAND_SERVER), check)


@pytest.mark.parametrize("bind", [_re_mounted, _bound_after_an_act])
def test_the_pooled_sessions_of_a_server_by_url_end_at_every_bind(deployment, evicted, bind):
    deployment.kept["acme"] = _tools("send")

    async def check() -> None:
        await _gated(bind)
        assert evicted == ["acme"]

    _serving(_manifest(), check)


def test_a_command_server_never_listed_waits_for_a_connection(deployment):
    async def check() -> None:
        (row,) = app.admin.list_failed_mcps()
        assert (row["title"], row["category"]) == ("acme", "auth")
        assert "connect" in row["message"]
        (again,) = await _gated(app.admin.reload_failed_mcps)
        assert (again["title"], again["status"]) == ("acme", "unavailable")
        assert _bound() == set()
        assert deployment.asked == []

    _serving(_manifest(launch=COMMAND_SERVER), check)


def test_the_status_and_the_rows_say_why_a_tool_is_not_bound(deployment):
    too_long = "x" * 60
    deployment.kept["acme"] = [
        *_tools("send", too_long, "Send"),
        mcp.types.Tool(name="odd", inputSchema={"type": "object", "properties": {"a": {"anyOf": []}}}),
    ]

    async def check() -> None:
        assert app.admin.live_mcp_status()["skipped"] == {
            "acme": [
                {"name": "acme__odd", "reason": "unusable_schema"},
                {"name": "acme__send", "reason": "acme__send is taken by connector acme"},
                {"name": f"acme__{too_long}", "reason": f"acme__{too_long} is longer than 64 characters"},
            ]
        }
        reasons = {row["name"]: row["unbound_reason"] for row in await app.admin.advertised_mcp_tools("acme")}
        assert reasons == {
            "acme__odd": "unusable_schema",
            "acme__send": None,
            f"acme__{too_long}": "name_too_long",
        }

    _serving(_manifest(), check)


# -- the listing inside a connection's act ------------------------------------------------------------


class _Connection:
    """The one connection the acts list with, as the store holds it; ``None`` once it is disconnected."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.held: ResolvedConnection | None = resolved_connection(CID, "acme", enabled_sub_services=["mail"])

        async def resolve(_connection_id: str, _principal: str) -> ResolvedConnection:
            assert self.held is not None
            return self.held

        async def load(connection_id: str, **_read: Any) -> Any:
            if self.held is None:
                raise ConnectionNotFoundError(connection_id)
            return SimpleNamespace(facts=self.held)

        monkeypatch.setattr(listing_module, "resolve_named_connection", resolve)
        monkeypatch.setattr(listing_module, "load_connection", load)

    def rewrite(self, **fields: Any) -> None:
        assert self.held is not None
        self.held = self.held.model_copy(update=fields)

    def reconnect(self) -> None:
        assert self.held is not None
        self.rewrite(credential_written_at=self.held.credential_written_at + timedelta(minutes=1))


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> _Connection:
    return _Connection(monkeypatch)


@pytest.fixture
def short_act_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entry_settings, "mcp_probe_timeout", lambda: 0.05)


async def _act() -> list[str]:
    return await app.admin.list_entries_with_connection(["acme"], CID, "alice")


@pytest.fixture
def late(monkeypatch: pytest.MonkeyPatch) -> asyncio.Semaphore:
    """Released once for each late outcome of an act's listing that has been applied."""
    applied = asyncio.Semaphore(0)
    apply = app._apply_late_act_listing

    async def recording(*args: Any) -> None:
        try:
            await apply(*args)
        finally:
            applied.release()

    monkeypatch.setattr(app, "_apply_late_act_listing", recording)
    return applied


async def _end(held: _Held, late: asyncio.Semaphore) -> None:
    """Let ``held`` answer and wait until its late outcome is applied."""
    held.release.set()
    await asyncio.wait_for(late.acquire(), WAIT_TIMEOUT_S)


@pytest.mark.usefixtures("connection", "short_act_wait")
def test_a_server_slower_than_the_acts_wait_is_started_once_and_listed_by_the_next_act(deployment, late, monkeypatch):
    async def check() -> None:
        deployment.asked.clear()
        slow = deployment.answers["acme"] = _Held(_tools("send"))
        assert await _act() == []
        (row,) = app.admin.list_failed_mcps()
        assert (row["title"], row["category"]) == ("acme", "starting")
        assert row["message"] == (
            "MCP server 'acme' start still in progress after 0.05s; it continues up to the start budget 300.05s; "
            "it binds once its start lists its tools"
        )
        assert await _act() == []
        assert deployment.asked == ["acme"]
        await _end(slow, late)
        assert _bound() == {"acme__send"}
        monkeypatch.setattr(entry_settings, "mcp_probe_timeout", lambda: WAIT_TIMEOUT_S)
        assert await _act() == ["acme"]

    _serving(_manifest(), check)


@pytest.mark.usefixtures("connection")
def test_an_act_waits_the_servers_own_start_budget(deployment, late):
    deployment.set(probe_timeout_seconds=0.05)

    async def check() -> None:
        slow = deployment.answers["acme"] = _Held(_tools("send"))
        assert await _act() == []
        assert app._failed_mcps["acme"]["message"].startswith(
            "MCP server 'acme' start still in progress after 0.05s; it continues up to the start budget 300.05s"
        )
        await _end(slow, late)
        assert _bound() == {"acme__send"}

    _serving(_manifest(), check)


@pytest.mark.usefixtures("connection")
def test_an_act_lists_a_server_that_comes_up_later_than_the_clients_connect_bound(deployment, monkeypatch, tmp_path):
    with stdio_servers_in(tmp_path, monkeypatch) as servers:
        end_every_bounded_connect(monkeypatch)
        launch = McpServerDescriptor(type="stdio", command=sys.executable, args=servers.entry().config.args)

        async def check() -> None:
            monkeypatch.setattr(app.clients, "client_ctx", client_ctx)
            assert await _act() == ["acme"]
            assert [tool.name for tool in deployment.kept["acme"]] == ["ping"]

        _serving(_manifest(launch=launch), check)


_of_the_act: contextvars.ContextVar[bool] = contextvars.ContextVar("of_the_act", default=False)


@pytest.mark.usefixtures("connection", "short_act_wait")
def test_a_listing_that_outlives_its_act_is_kept_and_bound_and_runs_in_no_context_of_it(deployment, late, monkeypatch):
    seen: list[bool] = []
    keep = listing_module.keep_listing

    async def recording(*args: Any) -> KeptListing:
        seen.append(_of_the_act.get())
        return await keep(*args)

    monkeypatch.setattr(listing_module, "keep_listing", recording)

    async def check() -> None:
        slow = deployment.answers["acme"] = _Held(_tools("send"))
        _of_the_act.set(True)
        assert await _act() == []
        await _end(slow, late)
        assert _bound() == {"acme__send"}
        assert app._failed_mcps == {}
        assert deployment.kept["acme"] == _tools("send")
        assert seen == [False]

    _serving(_manifest(), check)


@pytest.mark.usefixtures("connection")
def test_two_acts_at_once_start_the_server_once(deployment, monkeypatch):
    entered = asyncio.Semaphore(0)
    join_or_launch = mcp_start._flights.join_or_launch

    def recording(*args: Any) -> Any:
        entered.release()
        return join_or_launch(*args)

    async def check() -> None:
        monkeypatch.setattr(mcp_start._flights, "join_or_launch", recording)
        deployment.asked.clear()
        slow = deployment.answers["acme"] = _Held(_tools("send"))
        acts = asyncio.gather(_act(), _act())
        # The server answers once both acts wait for it: one still on its way would rightly start it anew.
        for _ in range(2):
            await asyncio.wait_for(entered.acquire(), WAIT_TIMEOUT_S)
        await asyncio.wait_for(slow.asked.wait(), WAIT_TIMEOUT_S)
        slow.release.set()
        assert await acts == [["acme"], ["acme"]]
        assert deployment.asked == ["acme"]

    _serving(_manifest(), check)


def _reconnect(_deployment: _Deployment, connection: _Connection) -> None:
    connection.reconnect()


def _change_the_sub_services(_deployment: _Deployment, connection: _Connection) -> None:
    connection.rewrite(enabled_sub_services=["files", "mail"])


def _edit_the_server(deployment: _Deployment, _connection: _Connection) -> None:
    deployment.set(exclude=["drop"])


@pytest.mark.usefixtures("short_act_wait")
@pytest.mark.parametrize("change", [_reconnect, _change_the_sub_services, _edit_the_server])
def test_an_act_after_a_change_lists_anew_and_the_older_answer_is_dropped(deployment, connection, late, change):
    async def check() -> None:
        deployment.asked.clear()
        old = deployment.answers["acme"] = _Held(_tools("old"))
        assert await _act() == []
        change(deployment, connection)
        await _gated(lambda: app._refresh_mounted_servers(["acme"]))
        new = deployment.answers["acme"] = _Held(_tools("new"))
        assert await _act() == []
        assert deployment.asked == ["acme", "acme"]
        await _end(old, late)
        assert "acme" not in deployment.kept
        assert app._failed_mcps["acme"]["category"] == "starting"
        await _end(new, late)
        assert _bound() == {"acme__new"}

    _serving(_manifest(), check)


@pytest.mark.usefixtures("short_act_wait")
def test_a_late_answer_for_a_connection_that_is_gone_is_dropped(deployment, connection, late):
    async def check() -> None:
        slow = deployment.answers["acme"] = _Held(_tools("send"))
        assert await _act() == []
        connection.held = None
        await _end(slow, late)
        assert "acme" not in deployment.kept
        assert _bound() == set()
        assert app._failed_mcps["acme"]["message"] == (
            f"acme: the listing with connection {CID} was not kept: the connection was disconnected meanwhile"
        )

    _serving(_manifest(), check)


@pytest.mark.usefixtures("connection", "short_act_wait")
@pytest.mark.parametrize("kept", [False, True], ids=["none-kept", "one-kept"])
def test_a_late_failure_is_recorded_only_where_no_listing_is_kept(deployment, late, caplog, kept):
    if kept:
        deployment.kept["acme"] = _tools("send")

    async def check() -> None:
        slow = deployment.answers["acme"] = _Held(RuntimeError("no such tool list"))
        assert await _act() == []
        assert ("acme" in app._failed_mcps) is not kept
        await _end(slow, late)
        text = f"acme: the listing with connection {CID} failed: no such tool list"
        if kept:
            assert app._failed_mcps == {}
            assert _bound() == {"acme__send"}
        else:
            record = app._failed_mcps["acme"]
            assert (record["category"], record["message"]) == ("error", text)
        assert text in caplog.text

    _serving(_manifest(), check)


@pytest.mark.usefixtures("connection")
def test_a_start_that_ended_before_the_act_records_it_leaves_no_starting_record(deployment):
    async def check() -> None:
        before = app._failed_mcps["acme"]
        start = StartId()
        start.ended = True
        pending = McpStartPending("acme", 0.05, 1.0, start=start)
        await app._settle_act_listing_failures([(app._server_configs()["acme"], pending)])
        assert app._failed_mcps["acme"] is before

    _serving(_manifest(), check)


@pytest.mark.usefixtures("connection")
def test_an_act_lists_a_command_server_and_binds_its_tools(deployment, monkeypatch):
    asked: list[str] = []

    async def list_entry_of(config: Any, connection: ResolvedConnection) -> list[mcp.types.Tool]:
        asked.append(connection.id)
        return _tools("send")

    monkeypatch.setattr(listing_module, "list_command_entry", list_entry_of)

    async def check() -> None:
        assert await _act() == ["acme"]
        assert asked == [CID]
        assert deployment.kept["acme"] == _tools("send")
        assert (await _gated(lambda: app.admin.bind_listed_mcps(["acme"])))[0]["status"] == "ok"
        assert _bound() == {"acme__send"}

    _serving(_manifest(launch=COMMAND_SERVER), check)
