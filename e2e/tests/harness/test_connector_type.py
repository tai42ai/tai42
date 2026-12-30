"""The third custom connector type: it registers once however often its module is imported, a record of it is read as
a connector that runs in its maker's session, and its example program answers what a call was given."""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from tai42_contract.connectors.types import CustomConnectorRecord, NoCredential, connector_types

from tai42_e2e.manifests import CONNECTOR_TYPE_MODULE
from tai42_e2e.manifests.connectors import CONNECTORS_TYPE_MODULE
from tai42_e2e_fixtures import connector_type, connector_type_of_connectors
from tai42_e2e_fixtures.connector_type import OWNER_SESSION, OWNER_SESSION_SOURCE, OWNER_SESSION_TYPE
from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.owner_session_server import TOOL

pytestmark = pytest.mark.needs("no-stack")


def test_a_second_import_of_the_module_leaves_the_type_registered_once() -> None:
    assert connector_type.__name__ == CONNECTOR_TYPE_MODULE
    importlib.reload(connector_type)
    assert [each.id for each in connector_types()].count(OWNER_SESSION_TYPE) == 1


def test_the_type_of_connectors_is_the_type_without_its_variables_and_registered_once() -> None:
    assert connector_type_of_connectors.__name__ == CONNECTORS_TYPE_MODULE
    importlib.reload(connector_type_of_connectors)
    (plain,) = [each for each in connector_types() if each.id == connector_type_of_connectors.OWNER_CONNECTORS_TYPE]
    assert [field.field for field in plain.definition] == ["source", "connectors"]
    assert (plain.launch, plain.session, plain.runs_as) == (OWNER_SESSION.launch, OWNER_SESSION.session, "optional")


def test_a_record_of_the_type_is_a_connector_whose_server_runs_its_program() -> None:
    now = datetime.now(UTC)
    descriptor = OWNER_SESSION.compile(
        CustomConnectorRecord(
            connector_id="relay_0a1b2c3d",
            name="relay",
            display_name="Relay",
            type=OWNER_SESSION_TYPE,
            definition={"source": OWNER_SESSION_SOURCE},
            credential=NoCredential(),
            owner="alice",
            created_at=now,
            updated_at=now,
        )
    )
    server = descriptor.sub_services["default"].mcp_server
    assert server is not None
    assert (server.type, server.command, server.args) == ("sandbox", "python3", ["server.py"])
    assert server.files == {"server.py": OWNER_SESSION_SOURCE}
    assert [way.credential.kind for way in descriptor.ways] == ["none"]


async def test_the_example_program_answers_a_fingerprint_of_each_value_its_call_was_given() -> None:
    meta = {
        "tai42/connections": {
            "by_token": {"access_token": "SENTINEL-token"},
            "by_fields": {"fields": {"account": "SENTINEL-field"}},
        },
        "tai42/variables": {"region": "SENTINEL-variable"},
    }
    async with Client(StdioTransport(sys.executable, ["-c", OWNER_SESSION_SOURCE])) as client:
        assert [tool.name for tool in await client.list_tools()] == [TOOL]
        given = await client.call_tool(TOOL, {}, meta=meta)
        nothing = await client.call_tool(TOOL, {})
    assert given.structured_content == {
        "connections": {
            "by_token": {"access_token": fingerprint("SENTINEL-token")},
            "by_fields": {"account": fingerprint("SENTINEL-field")},
        },
        "variables": {"region": fingerprint("SENTINEL-variable")},
    }
    assert nothing.structured_content == {"connections": {}, "variables": {}}
