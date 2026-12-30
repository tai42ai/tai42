"""What the tests of a custom connector's create and edit share: a type listed by its save, and a real store."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import mcp.types
import pytest
from tai42_contract.connectors.providers import (
    ConnectorCardinality,
    ConnectorDescriptor,
    ConnectorWay,
    McpServerDescriptor,
    SubServiceDescriptor,
    WayCredential,
)
from tai42_contract.connectors.types import ConnectorType, CredentialRule, CustomConnectorRecord, DefinitionField
from tai42_kit.clients import client_ctx
from tests._store_sql import execute_store_sql, fetch_store_value

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.connectors.custom import save
from tai42_skeleton.connectors.custom.descriptor import SUB_SERVICE_ID
from tai42_skeleton.connectors.oauth.discovery import DiscoveredAuthorization
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, CustomSource

from ..token_store_run import TokenStoreRun, real_token_store_run


def _compile(record: CustomConnectorRecord) -> ConnectorDescriptor:
    server = McpServerDescriptor(type="sandbox", command="serve", args=[record.definition["source"]])
    return ConnectorDescriptor(
        id=record.connector_id,
        category=record.category,
        ways=[ConnectorWay(id="connect", label="Connect", credential=WayCredential(kind="none"))],
        sub_services={
            SUB_SERVICE_ID: SubServiceDescriptor(id=SUB_SERVICE_ID, display_name=record.display_name, mcp_server=server)
        },
    )


#: A type whose server runs in its owner's session and is listed by the owner's save.
LISTED_BY_SAVE = ConnectorType(
    id="test-listed",
    label="Listed",
    description="Listed by its owner's save.",
    launch="sandbox",
    session="owner",
    listing="write",
    definition=(
        DefinitionField(field="source", label="Source", kind="text", required=True, starts=True),
        DefinitionField(field="accounts", label="Accounts", kind="connectors", required=False),
        DefinitionField(field="values", label="Values", kind="variables", required=False),
    ),
    credential=CredentialRule(kinds=("none",)),
    compile=_compile,
)


#: What a save answers for ``chat``, held in the field ``accounts``, where a person may hold many connections to it.
SEVERAL_ACCOUNTS = "accounts: Chat holds several accounts per person and cannot be used by code"


def reach_connectors(monkeypatch: pytest.MonkeyPatch, **cardinalities: ConnectorCardinality) -> None:
    """The connectors in every principal's reach: each id with how many connections a person may hold to it."""
    entries = {
        connector_id: ConnectorEntry(
            descriptor=ConnectorDescriptor(
                id=connector_id,
                category="other",
                cardinality=cardinality,
                ways=[ConnectorWay(id="connect", label="Connect", credential=WayCredential(kind="none"))],
                sub_services={},
            ),
            name=connector_id,
            source=CustomSource("mcp-url"),
            display_name=connector_id.title(),
            description="",
            icon_url=None,
        )
        for connector_id, cardinality in cardinalities.items()
    }
    monkeypatch.setattr(save, "connectors_in_reach", AsyncMock(return_value=entries))


def listed_tools(*names: str) -> list[mcp.types.Tool]:
    """The tools ``names`` as a server lists them."""
    return [mcp.types.Tool(name=name, inputSchema={"type": "object"}) for name in names]


_TABLES = (
    "custom_connectors",
    "connector_oauth_clients",
    "managed_entry_listings",
    "mounted_server_settings",
    "connector_connections",
)


@dataclass
class SaveRun:
    """The connectors one test saves under names of its own; ``connections`` is the real connection store."""

    connections: TokenStoreRun
    names: list[str] = field(default_factory=list)

    def name(self) -> str:
        """A fresh connector name, its rows deleted after the test."""
        name = f"c{uuid.uuid4().hex[:8]}_relay"
        self.names.append(name)
        return name

    async def connect(self, record: CustomConnectorRecord, owner: str) -> str:
        """A live connection of ``owner``'s to ``record``'s connector; its id."""
        made = self.connections.connection(b"sealed", owner=owner)
        changed = {"connector_id": record.connector_id, "connector_display_name": record.display_name}
        connection = type(made)(
            facts=made.facts.model_copy(update=changed),
            blob=made.blob,
            session_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        await self.connections.store.put(connection, create_only=True)
        return connection.facts.connection_id

    async def state(self, connection_id: str) -> tuple[str, str | None]:
        """The connection's state and its text, read through the store's cache."""
        held = await self.connections.store.get(connection_id, include_expired=True)
        assert held is not None
        return held.facts.state, held.facts.state_text

    async def drop(self) -> None:
        """Delete every row made under the run's names."""
        for name in self.names:
            for table in _TABLES:
                await execute_store_sql(f"DELETE FROM {table} WHERE connector_id LIKE %s || '\\_%%'", (name,))  # noqa: S608 constant tables  # pyright: ignore[reportArgumentType]
            await execute_store_sql("DELETE FROM tool_meta WHERE tool_name LIKE %s || '\\_\\_%%'", (name,))


async def label_tool(tool: str, display_name: str) -> None:
    """Give ``tool`` an overlay row that shows ``display_name``."""
    await execute_store_sql("INSERT INTO tool_meta (tool_name, display_name) VALUES (%s, %s)", (tool, display_name))


async def tool_label(tool: str) -> object:
    """The display name of ``tool``'s overlay row, ``None`` where it has none."""
    return await fetch_store_value("SELECT max(display_name) FROM tool_meta WHERE tool_name = %s", (tool,))


async def connectors_named(name: str) -> object:
    """How many connectors' records hold ``name``."""
    return await fetch_store_value("SELECT count(*) FROM custom_connectors WHERE name = %s", (name,))


@asynccontextmanager
async def real_save_run(monkeypatch: pytest.MonkeyPatch, needs: str) -> AsyncIterator[SaveRun]:
    """A run over the migrated live Postgres and Redis, the versioned store among them, its rows deleted after it;
    ``needs`` is what only they prove."""
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    async with real_token_store_run("custom_save", needs=needs) as connections:
        run = SaveRun(connections)
        try:
            yield run
        finally:
            await run.drop()


def discovered(issuer: str, resource: str, **found: Any) -> DiscoveredAuthorization:
    """What discovery answers for the server ``resource`` whose sign-in service is ``issuer``."""
    return DiscoveredAuthorization(
        **{
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "registration_endpoint": f"{issuer}/register",
            "revocation_endpoint": None,
            "resource": resource,
            "challenge_scopes": None,
            "scopes_supported": ("read",),
            "offline_access_supported": False,
            "token_endpoint_auth_methods_supported": None,
            "client_id_document_supported": False,
            "iss_parameter_supported": False,
            "authorization_servers": (issuer,),
            **found,
        }
    )
