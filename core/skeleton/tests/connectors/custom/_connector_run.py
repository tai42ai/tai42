"""Custom connectors on a real Postgres and Redis with everything a delete finds under them, and what stands of each."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import mcp.types
import pytest
from tai42_contract.connectors.models import ConnectionFacts
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tests._store_sql import execute_store_sql, fetch_store_value

from tai42_skeleton.connectors.custom.store import create_custom_connector, read_custom_connector
from tai42_skeleton.connectors.oauth.registration import RegisteredClient
from tai42_skeleton.connectors.store.client_store import ConnectorClientStore
from tai42_skeleton.connectors.store.listing_store import keep_listing
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings, write_mounted_settings
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.versioning import store as versioning_store

from ..token_store_run import TokenStoreRun, real_token_store_run
from ._records import custom_record

ISSUER = "https://id.acme.test"

_COUNTS = {
    "record": "SELECT count(*) FROM custom_connectors WHERE connector_id = %s",
    "clients": "SELECT count(*) FROM connector_oauth_clients WHERE connector_id = %s",
    "listings": "SELECT count(*) FROM managed_entry_listings WHERE connector_id = %s",
    "settings": "SELECT count(*) FROM mounted_server_settings WHERE connector_id = %s",
    "overlay": "SELECT count(*) FROM tool_meta WHERE tool_name LIKE %s || '\\_\\_%%'",
}
#: What stands of a connector :meth:`ConnectorRun.create` made.
WHOLE = {"record": 1, "clients": 2, "listings": 1, "settings": 1, "overlay": 2}
#: What stands of it once it is deleted.
NOTHING = dict.fromkeys(WHOLE, 0)


@dataclass
class ConnectorRun:
    """The connectors one test made; ``connections`` is the real connection store."""

    connections: TokenStoreRun
    made: list[CustomConnectorRecord] = field(default_factory=list)

    async def create(self, *, owner: str = "alice", tools: tuple[str, ...] = ("send", "read")) -> CustomConnectorRecord:
        """A connector of ``owner``'s with two clients, a kept listing of ``tools``, a settings row and overlay rows."""
        name = f"c{uuid.uuid4().hex[:8]}_relay"
        record = custom_record(
            connector_id=f"{name}_0a1b2c3d", name=name, owner=owner, runs_as=None, visibility="shared", shared_with="*"
        )
        self.made.append(record)
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.transaction(),
        ):
            await create_custom_connector(conn, record)
        connector_id, clients = record.connector_id, ConnectorClientStore()
        await clients.put_manual(connector_id, ISSUER, "own-client", "s3cret", "client_secret_post")
        await clients.add_dynamic(
            connector_id,
            ISSUER,
            RegisteredClient(
                client_id="registered",
                client_secret=None,
                auth_method="none",
                secret_expires_at=None,
                redirect_uri="https://app.example.com/callback",
            ),
        )
        listed = [mcp.types.Tool(name=tool, inputSchema={"type": "object"}) for tool in tools]
        await keep_listing(connector_id, connector_id, listed)
        await write_mounted_settings(
            MountedServerSettings(connector_id=connector_id, sub_service="default", exclude=[tools[-1]])
        )
        for tool in tools:
            await execute_store_sql("INSERT INTO tool_meta (tool_name) VALUES (%s)", (f"{name}__{tool}",))
        return record

    async def connect(self, record: CustomConnectorRecord, owner: str, **facts: Any) -> str:
        """A live connection of ``owner``'s to ``record``'s connector; its id."""
        made = self.connections.connection(b"sealed", owner=owner, **facts)
        changed = {"connector_id": record.connector_id, "connector_display_name": record.display_name}
        connection = type(made)(
            facts=made.facts.model_copy(update=changed),
            blob=made.blob,
            session_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        await self.connections.store.put(connection, create_only=True)
        return connection.facts.connection_id

    async def facts(self, connection_id: str) -> ConnectionFacts:
        """The connection as the store serves it, through its cache."""
        held = await self.connections.store.get(connection_id, include_expired=True)
        assert held is not None
        return held.facts

    async def standing(self, record: CustomConnectorRecord) -> dict[str, object]:
        """How many rows of each table stand for ``record``'s connector."""
        return {
            what: await fetch_store_value(sql, (record.name if what == "overlay" else record.connector_id,))  # pyright: ignore[reportArgumentType]
            for what, sql in _COUNTS.items()
        }

    async def client_ids(self, record: CustomConnectorRecord) -> set[str]:
        """The client ids stored for ``record``'s connector."""
        return {row.client_id for row in await ConnectorClientStore().of_connector(record.connector_id)}

    async def stored(self, record: CustomConnectorRecord) -> CustomConnectorRecord:
        """``record`` as its row now holds it."""
        held = await read_custom_connector(record.connector_id)
        assert held is not None
        return held

    async def drop(self) -> None:
        """Delete every row the run made."""
        for record in self.made:
            for table in (
                "custom_connectors",
                "connector_oauth_clients",
                "managed_entry_listings",
                "mounted_server_settings",
                "connector_connections",
            ):
                await execute_store_sql(f"DELETE FROM {table} WHERE connector_id = %s", (record.connector_id,))  # noqa: S608 constant tables  # pyright: ignore[reportArgumentType]
            await execute_store_sql("DELETE FROM tool_meta WHERE tool_name LIKE %s || '\\_\\_%%'", (record.name,))


@asynccontextmanager
async def real_connector_run(monkeypatch: pytest.MonkeyPatch, needs: str) -> AsyncIterator[ConnectorRun]:
    """A run over the migrated live Postgres and Redis, the versioned store among them, its rows deleted after it;
    ``needs`` is what only they prove."""
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    async with real_token_store_run("custom_it", needs=needs) as connections:
        run = ConnectorRun(connections)
        try:
            yield run
        finally:
            await run.drop()
