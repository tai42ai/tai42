"""Shared fakes + install helpers for the manifest-operation op-level oracles.

``_Admin`` / ``_install`` back the runtime ops (reload/deregister/list). ``_ReplaceStore``
+ ``_install_pipeline`` drive the replace pipeline (``update_manifest``); ``_MutateStore``
+ ``_install_mutate_pipeline`` drive the mutate pipeline (``set_mcp_config`` and the
per-entry / api_tools edits). ``_ReloadAdmin`` is the reload surface both pipelines call.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ConnectorRef
from tai42_contract.connectors.providers import ConnectorDescriptor, McpServerDescriptor
from tests.config.fake_pipeline import run_store_steps

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.custom.record import CustomConnectorOwnership
from tai42_skeleton.connectors.managed_listing import MountedServer
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, CustomSource, MarketplaceSource
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.operations.manifest import reads

from ..._fakes.bus import FakeBus
from ..._fakes.write_span import ExclusiveWriteStore


class _Admin:
    def __init__(
        self,
        *,
        live_manifest: dict | None = None,
        results: dict[str, object] | None = None,
        raise_for: str | None = None,
    ) -> None:
        self.calls: list[tuple] = []
        self.live_manifest = live_manifest if live_manifest is not None else {"mcp": [{"title": "svc"}]}
        self._results = results or {}
        self._raise_for = raise_for

    def _dispatch(self, method: str, *args: object) -> object:
        self.calls.append((method, *args))
        if self._raise_for == method:
            raise RuntimeError(f"{method} failed")
        return self._results.get(method)

    def list_failed_mcps(self) -> object:
        return self._dispatch("list_failed_mcps")

    def live_mcp_status(self) -> object:
        return self._dispatch("live_mcp_status")

    async def advertised_mcp_tools(self, title: str) -> object:
        return self._dispatch("advertised_mcp_tools", title)

    async def reload_mcp(self, title: str) -> object:
        return self._dispatch("reload_mcp", title)

    async def reload_failed_mcps(self) -> object:
        return self._dispatch("reload_failed_mcps")

    async def deregister_mcp(self, title: str) -> object:
        return self._dispatch("deregister_mcp", title)


def _install(
    monkeypatch: pytest.MonkeyPatch, *, admin: _Admin, backend: object = None, bus: FakeBus | None = None
) -> FakeBus:
    impl = SimpleNamespace(admin=admin, backends=SimpleNamespace(backend=backend))
    monkeypatch.setattr(tai42_app, "_impl", impl)
    bus = bus or FakeBus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus


def _mounted(connector_id: str, *, name: str | None = None, include: list[str] | None = None) -> MountedServer:
    """The one mounted server of ``connector_id``, a command in a sandbox, its tools served under ``name``."""
    return MountedServer(
        title=connector_id,
        connector=ConnectorEntry(
            descriptor=ConnectorDescriptor(id=connector_id),
            name=name or connector_id,
            source=MarketplaceSource(item=connector_id, plugin=connector_id),
            display_name=connector_id,
            description="",
            icon_url=None,
        ),
        prefix=name or connector_id,
        ref=ConnectorRef(connector_id=connector_id, sub_service="mail"),
        launch=McpServerDescriptor(type="sandbox", command="serve"),
        settings=MountedServerSettings(connector_id=connector_id, sub_service="mail", include=include or []),
        kept_tools=None,
    )


def _mount(monkeypatch: pytest.MonkeyPatch, *servers: MountedServer, in_reach: set[str]) -> None:
    """Mount ``servers`` on the live generation; the caller's reach holds the connectors ``in_reach``."""

    async def reach(principal: str | None) -> dict[str, None]:
        return dict.fromkeys(in_reach)

    monkeypatch.setattr(instance.app, "_mounted_servers", {server.title: server for server in servers})
    monkeypatch.setattr(reads, "connectors_in_reach", reach)


def _mounted_custom(connector_id: str, *, display_name: str) -> MountedServer:
    """The mounted server of the custom connector ``connector_id``, shown as ``display_name``."""
    server = _mounted(connector_id)
    connector = replace(server.connector, source=CustomSource(type="mcp-command"), display_name=display_name)
    return replace(server, connector=connector)


def _own_custom_connectors(monkeypatch: pytest.MonkeyPatch, owners: dict[str, str], names: dict[str, str]) -> None:
    """Store a custom connector's record per id of ``owners``; ``names`` holds the principal rows' display names."""

    async def ownership() -> list[tuple[str, CustomConnectorOwnership]]:
        return [(connector_id, CustomConnectorOwnership(owner=owner)) for connector_id, owner in owners.items()]

    async def display_names() -> dict[str, str]:
        return names

    monkeypatch.setattr(reads, "custom_connectors_ownership", ownership)
    monkeypatch.setattr(reads, "principal_display_names", display_names)


class _ReplaceStore(ExclusiveWriteStore):
    """A config manager whose ``replace_manifest`` records and persists the whole
    posted document — the seam the update_manifest pipeline drives."""

    def __init__(self, *, manifest: dict | None = None, env: dict | None = None) -> None:
        super().__init__()
        self.manifest: dict = manifest if manifest is not None else {}
        self.env: dict = env if env is not None else {}
        self.replaced: list[dict] = []

    def replace_manifest(self, document: dict) -> dict:
        self.replaced.append(dict(document))
        self.manifest = dict(document)
        return dict(document)

    def read_manifest_preserved(self) -> dict:
        return dict(self.manifest)

    def read_defaults_manifest_preserved(self) -> dict:
        return {}

    def read_env(self) -> dict:
        return dict(self.env)


class _MutateStore(ExclusiveWriteStore):
    """A config manager whose ``mutate_manifest`` runs the guarded mutator on a copy of
    the stored document and persists only if it returns without raising — the seam a manifest
    write pipeline drives (a raise inside leaves the store untouched). ``env`` is the stored
    env the manifest's markers are validated against."""

    def __init__(self, *, manifest: dict | None = None, env: dict | None = None) -> None:
        super().__init__()
        self.manifest: dict = manifest if manifest is not None else {}
        self.env: dict = env if env is not None else {}
        self.persisted: list[dict] = []

    def mutate_manifest(self, mutator: Any) -> dict:
        document = deepcopy(self.manifest)
        mutator(document)  # a raise here propagates before any persist
        self.manifest = document
        self.persisted.append(deepcopy(document))
        return document

    def read_manifest_preserved(self) -> dict:
        return deepcopy(self.manifest)

    def read_defaults_manifest_preserved(self) -> dict:
        return {}

    def read_env(self) -> dict:
        return dict(self.env)


class _ReloadAdmin:
    def __init__(
        self,
        result: dict | None = None,
        served: dict[str, list[str]] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.result = result if result is not None else {"status": "ok", "env_keys": 0, "awaiting_respawn": []}
        self.raises = raises
        self.served = served if served is not None else {}
        self.calls = 0
        self.listed: list[str] = []

    async def reload_from(
        self, env: dict[str, str], read_manifest: Any, *, ownership: Any, persist: Any, settled: Any
    ) -> dict:
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        await run_store_steps(persist, settled)
        return self.result

    async def served_mcp_names(self, config: Any) -> list[str]:
        self.listed.append(config.title)
        return list(self.served.get(config.title, []))


def _install_pipeline(
    monkeypatch: pytest.MonkeyPatch, *, store: _ReplaceStore, admin: _ReloadAdmin, backend: object = None
) -> FakeBus:
    impl = SimpleNamespace(
        config=SimpleNamespace(config_manager=store),
        admin=admin,
        backends=SimpleNamespace(backend=backend),
    )
    monkeypatch.setattr(tai42_app, "_impl", impl)
    bus = FakeBus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus


def _install_mutate_pipeline(monkeypatch: pytest.MonkeyPatch, *, store: _MutateStore, admin: _ReloadAdmin) -> FakeBus:
    impl = SimpleNamespace(
        config=SimpleNamespace(config_manager=store),
        admin=admin,
        backends=SimpleNamespace(backend=None),
    )
    monkeypatch.setattr(tai42_app, "_impl", impl)
    bus = FakeBus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus
