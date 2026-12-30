"""What a deployment keeps for a connector, in memory: its connections, clients, servers' settings, kept listings
and its tools' overlay rows, wired where the uninstall reaches each."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import mcp.types
import pytest
from tai42_contract.connectors.models import ConnectionFacts, ConnectionRecord
from tai42_contract.manifest import ExtensionElement
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.oauth.client import RevokeOutcome
from tai42_skeleton.connectors.service import connection_service
from tai42_skeleton.connectors.service.connection_service import letting_go
from tai42_skeleton.connectors.service.connection_service.letting_go import LettingGo
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.connectors.store.persistence import sealed_connection
from tai42_skeleton.marketplace import connector_rules

from .._deployment_settings import turn_default_database_on
from ..connectors._connections_pg import wire_store
from ..connectors.client_store_fake import FakeClientStore
from ..connectors.conftest import TEST_KEK_B64, make_oauth_record


class ConnectorStores:
    """The stores, and the vendor: ``let_go`` holds what each revocation asked of it was made with, in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONNECTORS_KEK", TEST_KEK_B64)
        turn_default_database_on(monkeypatch)
        reset_all_settings()
        _, self._pg = wire_store(monkeypatch)
        self.clients = FakeClientStore()
        self.settings: list[MountedServerSettings] = []
        self.kept: dict[str, list[mcp.types.Tool]] = {}
        self.overlays: set[str] = set()
        self.let_go: list[tuple[str, LettingGo | None]] = []

        monkeypatch.setattr(client_store, "active_client_store", lambda: self.clients)
        monkeypatch.setattr(connector_rules, "read_mounted_settings", self._read_settings)
        monkeypatch.setattr(connector_rules, "delete_mounted_settings", self._delete_settings)
        monkeypatch.setattr(connector_rules, "read_kept_listing", self._read_kept)
        monkeypatch.setattr(connector_rules, "forget_kept_listings", self._forget_kept)
        monkeypatch.setattr(
            connector_rules, "tool_meta_store", lambda: SimpleNamespace(delete_meta=self._delete_overlay)
        )
        monkeypatch.setattr(connection_service, "connection_lock", _unlocked)
        monkeypatch.setattr(letting_go, "revoke_grant", self.vendor_revokes)

    async def vendor_revokes(self, record: ConnectionRecord, means: LettingGo | None = None) -> RevokeOutcome:
        self.let_go.append((record.connection_id, means))
        return RevokeOutcome(outcome="success")

    def connect(self, connection_id: str, **facts: object) -> None:
        """Keep an ``oauth`` connection of ``facts``."""
        self._pg.keep(sealed_connection(make_oauth_record(connection_id=connection_id, **facts)))  # type: ignore[arg-type]

    def connection(self, connection_id: str) -> ConnectionFacts:
        return self._pg.held(connection_id).facts

    def add_client(self, connector_id: str) -> None:
        self.clients.add_row(
            connector_id=connector_id, issuer="https://auth.example.com", client_id="client", source="manual"
        )

    def list_tools(self, title: str, *names: str) -> None:
        """Keep the listing of the server ``title``."""
        self.kept[title] = [mcp.types.Tool(name=name, inputSchema={"type": "object"}) for name in names]

    def extend(self, connector_id: str, sub_service: str, extensions: dict[str, list[list[ExtensionElement]]]) -> None:
        """Store the settings of the connector's server, ``extensions`` attached."""
        self.settings.append(
            MountedServerSettings(connector_id=connector_id, sub_service=sub_service, extensions=extensions)
        )

    async def _read_settings(self, connector_id: str) -> list[MountedServerSettings]:
        return [row for row in self.settings if row.connector_id == connector_id]

    async def _delete_settings(self, connector_ids: Sequence[str]) -> None:
        self.settings = [row for row in self.settings if row.connector_id not in connector_ids]

    async def _read_kept(self, title: str) -> KeptListing | None:
        tools = self.kept.get(title)
        return None if tools is None else KeptListing(title, title, tools, datetime(2026, 1, 1, tzinfo=UTC))

    async def _forget_kept(self, titles: Sequence[str]) -> int:
        return len([self.kept.pop(title) for title in titles if title in self.kept])

    async def _delete_overlay(self, tool_name: str) -> None:
        self.overlays.discard(tool_name)


@asynccontextmanager
async def _unlocked(_connection_id: str) -> AsyncIterator[None]:
    yield
