"""What a command server's requests read of its connector's record, and whose connection a call to it is served."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import mcp.types
import pytest
from fastmcp.tools.function_tool import FunctionTool
from tai42_contract.connectors import types as contract_types
from tai42_contract.connectors.call import call_connection as bound_connection
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError, ConnectorOutOfReachError
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.connectors.providers import McpServerDescriptor
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.connectors.types import CustomConnectorRecord, DefinitionField, register_connector_type

from tai42_skeleton.connectors import command_requests, token_injection
from tai42_skeleton.connectors.command_entry import CommandServerEntry
from tai42_skeleton.connectors.command_requests import CommandServerRecord, call_command_entry
from tai42_skeleton.connectors.command_server import doors
from tai42_skeleton.connectors.command_server.asking import CommandServerAsking, ConnectionAsking, OwnerAsking
from tai42_skeleton.connectors.custom import command_record, reach
from tai42_skeleton.connectors.custom.command_record import read_command_server_record
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.custom.record import CustomConnectorOwnership
from tai42_skeleton.connectors.managed_listing import MountedServer, mounted_server
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime import resolver
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.connectors.store.persistence import sealed_connection
from tai42_skeleton.connectors.types import MCP_COMMAND
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding import call_connection
from tai42_skeleton.tools.binding.resolution import MCP_VIRTUAL_MODULE_PREFIX

from ..._fakes.caller_identity import caller_identity, executing_as
from ..._fakes.ownership_check import every_role_reads_every_feature
from ..._fakes.resolved_connection import resolved_connection
from ..conftest import CID, installed, make_form_record, make_oauth_descriptor
from ._records import custom_record

# Registers the read as a boot does.
import_module("tai42_skeleton.app.lifecycle.component_import")

RELAY = "relay_0a1b2c3d"
LISTED = datetime(2026, 2, 1, tzinfo=UTC)
TOOLBOX: dict[str, Any] = {
    "type": "toolbox",
    "definition": {"command": "uvx", "accounts": ["acme", "notes"], "more": ["acme"], "values": ["REGION"]},
}


class _Held:
    """The one stored record, as the registry and the store hold it."""

    def __init__(self) -> None:
        self.record: CustomConnectorRecord | None = None

    def hold(self, **fields: Any) -> None:
        self.record = custom_record(**fields)
        registry.hold_custom_connectors([custom_connector_entry(self.record)])

    async def read(self, connector_id: str) -> CustomConnectorRecord | None:
        assert connector_id == RELAY
        return self.record


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Held]:
    """``toolbox`` is a type whose server runs for its owner, with the owner's connectors and variables."""
    stored = _Held()
    monkeypatch.setattr(command_record, "read_custom_connector", stored.read)
    monkeypatch.setattr(contract_types, "_CONNECTOR_TYPES", dict(contract_types._CONNECTOR_TYPES))
    fields = (
        DefinitionField(field="command", label="Command", kind="text", required=True),
        DefinitionField(field="accounts", label="Accounts", kind="connectors", required=False),
        DefinitionField(field="more", label="More", kind="connectors", required=False),
        DefinitionField(field="values", label="Values", kind="variables", required=False),
    )
    register_connector_type(
        MCP_COMMAND.model_copy(
            update={"id": "toolbox", "session": "owner", "runs_as": "optional", "definition": fields}
        )
    )
    with registry.registrations_fresh():
        registry.register_connector(installed(make_oauth_descriptor()))
        yield stored


async def test_a_record_is_answered_as_it_stands_at_each_read(held: _Held) -> None:
    held.hold(sandbox_profile="small")
    assert await read_command_server_record(RELAY) == CommandServerRecord(
        type_id="mcp-command",
        display_name="Relay",
        owner="alice",
        launch=McpServerDescriptor(
            type="sandbox", command="uvx", args=["relay-server"], env={"REGION": "eu", "LOG": "info"}
        ),
        profile="small",
        session="connection",
    )
    held.hold(owner="bob", prepared={"a.lock": "x==1"}, runs_as="k-bob", runs_as_fingerprint="fp-bob", **TOOLBOX)
    assert await read_command_server_record(RELAY) == CommandServerRecord(
        type_id="toolbox",
        display_name="Relay",
        owner="bob",
        launch=McpServerDescriptor(type="sandbox", command="uvx"),
        session="owner",
        prepared={"a.lock": "x==1"},
        connectors=("acme", "notes"),
        variables=("REGION",),
        runs_as="k-bob",
        runs_as_fingerprint="fp-bob",
    )


async def test_a_record_no_longer_there_is_refused(held: _Held) -> None:
    with pytest.raises(ConnectorOutOfReachError, match=f"^connector {RELAY} is not yours or does not exist$"):
        await read_command_server_record(RELAY)


@pytest.fixture
def connected(held: _Held, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Who holds a connection of the connector, alice's and shared with carol, its server run for its owner."""
    every_role_reads_every_feature(monkeypatch)
    held.hold(visibility="shared", shared_with=["carol"], **TOOLBOX)
    holders: set[str] = set()

    async def ownership() -> list[tuple[str, CustomConnectorOwnership]]:
        assert held.record is not None
        fields = set(CustomConnectorOwnership.model_fields)
        return [(RELAY, CustomConnectorOwnership(**held.record.model_dump(include=fields)))]

    async def usable_connections(connector_id: str, principal: str) -> list[StoredConnection]:
        if principal not in holders:
            return []
        made = make_form_record(connector_id=connector_id, owner=principal, enabled_sub_services=["default"])
        return [sealed_connection(made.rewritten({"kind": "none", "config_values": {}}))]

    monkeypatch.setattr(reach, "custom_connectors_ownership", ownership)
    monkeypatch.setattr(resolver, "token_store", lambda: SimpleNamespace(usable_connections=usable_connections))
    return holders


async def _bound_by_the_dispatch(server: MountedServer) -> ResolvedConnection:
    def where() -> None:
        """A tool of the server."""

    where.__module__ = f"{MCP_VIRTUAL_MODULE_PREFIX}{server.title}"
    dispatching = await call_connection.call_connection_of(
        Manifest.model_validate({}), {server.title: server}, FunctionTool.from_function(where), {}
    )
    with dispatching:
        return bound_connection()


async def _resolved_outside_a_dispatch(server: MountedServer) -> ResolvedConnection:
    return await token_injection.connection_served(server.config)


_Serving = Callable[[MountedServer], Awaitable[ResolvedConnection]]
_each_door = pytest.mark.parametrize("serving", [_bound_by_the_dispatch, _resolved_outside_a_dispatch])


@_each_door
async def test_a_sharee_s_own_connection_is_served_where_the_owner_holds_none(
    connected: set[str], serving: _Serving
) -> None:
    connected.add("carol")
    with executing_as(caller_identity("carol")):
        served = await serving(mounted_server(registry.get_connector(RELAY), "default", None, None))
    assert served.owner == "carol"


@_each_door
async def test_a_sharee_who_holds_no_connection_is_refused_whatever_the_owner_holds(
    connected: set[str], serving: _Serving
) -> None:
    connected.add("alice")
    with (
        executing_as(caller_identity("carol")),
        pytest.raises(ConnectionRefusedByResolverError, match=r"^you have no connection for Relay: connect it$"),
    ):
        await serving(mounted_server(registry.get_connector(RELAY), "default", None, None))


@pytest.fixture
def resolved_for(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The principal of each connection resolved for a call, at the dispatch or beside it."""
    asked: list[str | None] = []

    async def resolve(
        connector_id: str, principal: str | None, _chosen: str | None = None, **_admitted: Any
    ) -> ResolvedConnection:
        asked.append(principal)
        answer = resolved_connection(CID, connector_id, enabled_sub_services=["default"])
        return answer.model_copy(update={"owner": principal})

    for module in (call_connection, token_injection):
        monkeypatch.setattr(module, "resolve_connection", resolve)
    return asked


@pytest.mark.parametrize(
    ("fields", "person", "asking"), [({}, "carol", ConnectionAsking), (TOOLBOX, "alice", OwnerAsking)]
)
async def test_a_call_reaches_the_server_for_the_one_its_type_says(
    held: _Held,
    monkeypatch: pytest.MonkeyPatch,
    resolved_for: list[str | None],
    fields: dict[str, Any],
    person: str,
    asking: type[CommandServerAsking],
) -> None:
    held.hold(**fields)
    asked: list[CommandServerAsking] = []

    async def call(given: CommandServerAsking, *_: Any) -> mcp.types.CallToolResult:
        asked.append(given)
        return mcp.types.CallToolResult(content=[])

    async def kept(title: str) -> KeptListing:
        return KeptListing(title, RELAY, [], LISTED)

    monkeypatch.setattr(doors, "call_command_server", call)
    monkeypatch.setattr(command_requests, "read_kept_listing", kept)
    server = mounted_server(registry.get_connector(RELAY), "default", None, None)
    assert isinstance(server.config, CommandServerEntry)

    with executing_as(caller_identity("carol")):
        await call_command_entry(server.config, "where", {})

    assert resolved_for == ["carol"]
    [given] = asked
    assert isinstance(given, asking)
    assert given.person == person


@pytest.mark.parametrize("fields", [{}, TOOLBOX], ids=["connection", "owner"])
async def test_the_dispatch_binds_the_caller_s_connection_whoever_the_server_runs_for(
    held: _Held, resolved_for: list[str | None], fields: dict[str, Any]
) -> None:
    held.hold(**fields)
    server = mounted_server(registry.get_connector(RELAY), "default", None, None)

    with executing_as(caller_identity("carol")):
        assert (await _bound_by_the_dispatch(server)).owner == "carol"

    assert resolved_for == ["carol"]
