"""A booted app with one connector, whose one server's listing is kept: ``acme``, installed, or a custom one.

The stored settings of its server, the kept listing, the config store and the worker bus are in memory.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import mcp.types
import pytest
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_contract.presets import PresetBody

import tai42_skeleton.connectors.managed_listing as listing_module
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.lifecycle import mcp_probe, mcp_reload
from tai42_skeleton.config.service import mounted_settings as service_module
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.config.service.serving_side import ServingSideChecks
from tai42_skeleton.connectors import mounted_servers
from tai42_skeleton.connectors.custom import ownership, reach
from tai42_skeleton.connectors.custom.record import CustomConnectorOwnership
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import owned_tools

from ..config.fake_pipeline import FakeConfigStore, _service
from ..connectors.conftest import form_descriptor, installed
from .bus import FakeBus
from .combo_check_app import EXTENSIONS_MODULE

#: The fleet act a stored write of the server's settings publishes.
CONNECTOR_CHANGED = {"op": "connector_changed", "connector_id": "acme"}


class MountedDeployment:
    """The stored settings, the kept listing's tool names, the config store and the worker bus."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.settings = MountedServerSettings(connector_id="acme", sub_service="mail")
        self.writes: list[MountedServerSettings] = []
        self.listed = ["send", "Read-All", "drop"]
        self.custom: CustomConnectorRecord | None = None
        self.presets: dict[str, PresetBody] = {}
        self.store = FakeConfigStore()
        self.bus = FakeBus(origin="serve-test")

        async def read_settings(connector_id: str | None = None) -> list[MountedServerSettings]:
            return [self.settings]

        async def write_settings(settings: MountedServerSettings) -> None:
            self.store.events.append("write_settings")
            self.writes.append(settings)
            self.settings = settings

        async def read_kept(title: str) -> KeptListing:
            schema = {"type": "object", "properties": {}}
            tools = [mcp.types.Tool(name=name, inputSchema=schema) for name in self.listed]
            return KeptListing(title, self.settings.connector_id, tools, datetime(2026, 1, 1, tzinfo=UTC))

        async def read_listings(_connector_id: str | None = None) -> list[KeptListing]:
            return [await read_kept(self.settings.connector_id)]

        async def list_custom() -> list[CustomConnectorRecord]:
            return [] if self.custom is None else [self.custom]

        async def read_custom(connector_id: str) -> CustomConnectorRecord | None:
            return next((each for each in await list_custom() if each.connector_id == connector_id), None)

        async def custom_ownership() -> list[tuple[str, CustomConnectorOwnership]]:
            fields = set(CustomConnectorOwnership.model_fields)
            return [
                (each.connector_id, CustomConnectorOwnership(**each.model_dump(include=fields)))
                for each in await list_custom()
            ]

        async def list_active_bodies(_facet: Any) -> dict[str, PresetBody]:
            return dict(self.presets)

        for module in (mounted_servers, listing_module, mcp_probe, mcp_reload):
            monkeypatch.setattr(module, "listing_store_configured", lambda: True)
        for module in (listing_module, mcp_probe):
            monkeypatch.setattr(module, "read_kept_listing", read_kept)
        monkeypatch.setattr(mounted_servers, "read_all_listings", read_listings)
        monkeypatch.setattr(mounted_servers, "read_connector_listings", read_listings)
        monkeypatch.setattr(mounted_servers, "list_custom_connectors", list_custom)
        for module in (mounted_servers, ownership):
            monkeypatch.setattr(module, "read_custom_connector", read_custom)
        for module in (reach, owned_tools):
            monkeypatch.setattr(module, "custom_connectors_ownership", custom_ownership)
        monkeypatch.setattr(mounted_servers, "read_mounted_settings", read_settings)
        monkeypatch.setattr(service_module, "write_mounted_settings", write_settings)
        monkeypatch.setattr(type(app.presets), "list_active_bodies", list_active_bodies)
        monkeypatch.setattr(
            ConfigService,
            "from_app",
            classmethod(lambda cls: self._pipeline()),
        )

    def hold_custom(self, record: CustomConnectorRecord) -> None:
        """Serve the custom connector ``record`` in place of ``acme``, its server's settings empty."""
        self.custom = record
        self.settings = MountedServerSettings(connector_id=record.connector_id, sub_service="default")

    def _pipeline(self) -> ConfigService:
        checks = ServingSideChecks(app)
        return _service(self.store, admin=app.admin, bus=self.bus, live_surface_checks=checks)[0]

    @asynccontextmanager
    async def serving(self) -> AsyncIterator[None]:
        connectors = [] if self.custom else [installed(form_descriptor("acme", "mail")).model_dump(mode="json")]
        extensions = {"extensions_modules": [EXTENSIONS_MODULE, "tests.app._fixtures.pause_extensions"]}
        async with app.app_context(Manifest.model_validate({"connectors": connectors, **extensions})):
            self._monkeypatch.setattr(app, "_bus", self.bus)
            yield


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[MountedDeployment]:
    with registry.registrations_fresh():
        yield MountedDeployment(monkeypatch)
