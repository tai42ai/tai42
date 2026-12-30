"""The shipped custom connector types over a server its maker names, each read as a connector from a record of it."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorLines, McpServerDescriptor
from tai42_contract.connectors.types import CustomConnectorRecord, connector_types, get_connector_type, lines_for_owner

from tai42_skeleton.code_tools.type import CODE_PYTHON
from tai42_skeleton.connectors.oauth.authorization import resolve_authorization, resolve_client
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError
from tai42_skeleton.connectors.types import MCP_COMMAND, MCP_URL

from .client_store_fake import FakeClientStore
from .oauth_fakes import FakeOAuthServer

_AT = datetime(2026, 1, 1, tzinfo=UTC)
_BY_URL = {"type": "mcp-url", "definition": {"url": "https://relay.example/mcp"}}
_BY_COMMAND = {"type": "mcp-command", "definition": {"command": "uvx"}}


def _compiled(**fields: Any) -> ConnectorDescriptor:
    record = CustomConnectorRecord.model_validate(
        {
            "owner": "alice",
            "connector_id": "relay_0a1b2c3d",
            "name": "relay",
            "display_name": "Relay",
            "credential": {"kind": "none"},
            "created_at": _AT,
            "updated_at": _AT,
            **fields,
        }
    )
    connector_type = get_connector_type(record.type)
    assert connector_type is not None
    return connector_type.compile(record)


def _server(descriptor: ConnectorDescriptor) -> McpServerDescriptor:
    (sub_service,) = descriptor.sub_services.values()
    assert sub_service.mcp_server is not None
    return sub_service.mcp_server


def _signed_in(issuer: str, resource: str) -> dict[str, Any]:
    return {
        "kind": "oauth",
        "issuer": issuer,
        "resource": resource,
        "scopes": ["read"],
        "registration_published": False,
        "client_document_accepted": False,
    }


def test_the_shipped_types_are_registered_by_the_module():
    shipped = (MCP_URL, MCP_COMMAND, CODE_PYTHON)
    assert [get_connector_type(connector_type.id) for connector_type in shipped] == list(shipped)
    assert {"mcp-url", "mcp-command", "code-python"} <= {connector_type.id for connector_type in connector_types()}


def test_a_server_by_url_is_reached_over_http_with_the_maker_s_headers():
    descriptor = _compiled(
        **{**_BY_URL, "definition": {**_BY_URL["definition"], "headers": {"X-Team": "blue"}}}, category="data"
    )
    assert (descriptor.id, descriptor.category, descriptor.lines) == ("relay_0a1b2c3d", "data", ConnectorLines())
    assert {key: sub.display_name for key, sub in descriptor.sub_services.items()} == {"default": "Relay"}
    assert _server(descriptor) == McpServerDescriptor(
        type="http", url="https://relay.example/mcp", extra_headers={"X-Team": "blue"}
    )
    assert _server(_compiled(**_BY_URL)).extra_headers == {}


def test_a_server_by_command_is_launched_in_a_sandbox():
    definition = {"command": "uvx", "args": ["relay-server", "--quiet"], "env": {"MODE": "fast"}}
    descriptor = _compiled(type="mcp-command", definition=definition)
    assert _server(descriptor) == McpServerDescriptor(
        type="sandbox", command="uvx", args=["relay-server", "--quiet"], env={"MODE": "fast"}
    )
    assert descriptor.lines == MCP_COMMAND.lines
    assert _server(_compiled(**_BY_COMMAND)) == McpServerDescriptor(type="sandbox", command="uvx")


def test_a_command_s_connect_line_names_its_owner():
    lines = lines_for_owner(_compiled(**_BY_COMMAND).lines, "Alice")
    assert lines.connect is not None
    assert lines.connect.startswith("This server is Alice's MCP server. It runs in your sandbox")


@pytest.mark.parametrize("by", [_BY_URL, _BY_COMMAND])
def test_a_connector_with_no_credential_is_connected_with_nothing(by: dict[str, Any]):
    (way,) = _compiled(**by).ways
    assert (way.id, way.label, way.credential.kind) == ("connect", "Connect", "none")


@pytest.mark.parametrize(
    ("by", "name", "key", "target", "prefix"),
    [
        (_BY_URL, "X-Api-Key", "x_api_key", "header", "Token "),
        (_BY_COMMAND, "RELAY_KEY", "relay_key", "env", ""),
    ],
)
def test_a_form_field_is_sent_under_its_name(by: dict[str, Any], name: str, key: str, target: str, prefix: str):
    declared = {"name": name, "label": "Key", "prefix": prefix}
    optional = {"name": "REGION", "label": "Region", "secret": False, "required": False}
    (way,) = _compiled(**by, credential={"kind": "form", "fields": [declared, optional]}).ways
    assert (way.id, way.label, way.credential.kind) == ("credentials", "Enter credentials", "form")
    assert [field.model_dump() for field in way.credential.fields] == [
        {
            "key": key,
            "label": "Key",
            "target": target,
            "name": name,
            "prefix": prefix,
            "required": True,
            "secret": True,
        },
        {
            "key": "region",
            "label": "Region",
            "target": target,
            "name": "REGION",
            "prefix": "",
            "required": False,
            "secret": False,
        },
    ]


def test_a_sign_in_is_discovered_from_the_server_s_url():
    descriptor = _compiled(**_BY_URL, credential=_signed_in("https://login.example", "https://relay.example/mcp"))
    (way,) = descriptor.ways
    assert (way.id, way.label, way.credential.kind) == ("signin", "Sign in", "oauth")
    assert descriptor.is_discovered
    assert descriptor.discovery_url == "https://relay.example/mcp"


@pytest.mark.usefixtures("allow_loopback", "fresh_discovery_cache")
async def test_a_client_stored_for_one_sign_in_service_is_never_used_at_another(
    fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    url = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm")
    fake.json("/prm", {"resource": url, "authorization_servers": [f"{fake.base}/here"]})
    fake.authorization_server("/here")
    descriptor = _compiled(type="mcp-url", definition={"url": url}, credential=_signed_in(f"{fake.base}/here", url))
    elsewhere = f"{fake.base}/elsewhere"
    client_store_fake.add_row(connector_id=descriptor.id, issuer=elsewhere, client_id="app", source="manual")

    resolved = await resolve_authorization(descriptor)
    assert resolved.issuer == f"{fake.base}/here"
    with pytest.raises(ConnectorClientRequiredError):
        await resolve_client(descriptor, resolved, redirect_uri="https://app.example.com/callback")
    with pytest.raises(OAuthDiscoveryError, match="does not list"):
        await resolve_authorization(descriptor, bound_issuer=elsewhere)

    client_store_fake.add_row(connector_id=descriptor.id, issuer=f"{fake.base}/here", client_id="own", source="manual")
    client = await resolve_client(descriptor, resolved, redirect_uri="https://app.example.com/callback")
    assert client.client_id == "own"


@pytest.mark.parametrize(
    ("pattern", "legal", "illegal"),
    [
        (MCP_URL.credential.field_name, ["Authorization", "X-Key-2"], ["2-Key", "X_Key", "X Key", ""]),
        (MCP_COMMAND.credential.field_name, ["TOKEN", "RELAY_KEY_2"], ["token", "2_KEY", "RELAY-KEY", ""]),
    ],
)
def test_a_field_is_named_as_what_it_is_sent_as(pattern: str, legal: list[str], illegal: list[str]):
    assert all(re.fullmatch(pattern, name) for name in legal)
    assert not any(re.fullmatch(pattern, name) for name in illegal)


def test_the_fields_a_connection_is_given_for_end_it_when_edited():
    marked = {
        connector_type.id: [field.field for field in connector_type.definition if field.ends_connections]
        for connector_type in (MCP_URL, MCP_COMMAND, CODE_PYTHON)
    }
    assert marked == {"mcp-url": ["url"], "mcp-command": ["command", "args", "env"], "code-python": []}
