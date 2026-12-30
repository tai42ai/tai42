"""Unit test wiring: the connectors the managed dispatch entries reference."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture
def managed_providers() -> Iterator[None]:
    """The connectors the managed entries of the dispatch tests reference, each entry on its connector's own server.

    ``relay`` (an ``oauth`` way; ``inbox`` at ``https://inbox.test/sse``) and ``acme`` (a ``form`` way;
    ``api`` at ``https://acme.test/mcp``), so the connector's-own-server check passes them.
    """
    from tai42_contract.connectors.installed import InstalledConnector
    from tai42_contract.connectors.providers import (
        ConfigFieldSpec,
        ConnectorDescriptor,
        ConnectorWay,
        McpServerDescriptor,
        OAuthEndpoints,
        OAuthSignIn,
        SubServiceDescriptor,
        WayCredential,
    )

    from tai42_skeleton.connectors.providers import registry

    sign_in = OAuthSignIn(
        endpoints=OAuthEndpoints(authorize="https://relay.test/authorize", token="https://relay.test/token"),
        issuer="https://relay.test",
    )
    relay = ConnectorDescriptor(
        id="relay",
        category="productivity",
        ways=[ConnectorWay(id="signin", label="Sign in", credential=WayCredential(kind="oauth", oauth=sign_in))],
        sub_services={
            "inbox": SubServiceDescriptor(
                id="inbox",
                display_name="Inbox",
                scopes=["inbox.read"],
                mcp_server=McpServerDescriptor(type="http", url="https://inbox.test/sse"),
            ),
        },
    )
    key = ConfigFieldSpec(key="x_api_key", label="Key", target="header")
    acme = ConnectorDescriptor(
        id="acme",
        category="data",
        ways=[ConnectorWay(id="key", label="Key", credential=WayCredential(kind="form", fields=[key]))],
        sub_services={
            "api": SubServiceDescriptor(
                id="api",
                display_name="API",
                mcp_server=McpServerDescriptor(type="http", url="https://acme.test/mcp"),
            ),
        },
    )
    registry.reset_registry()
    for descriptor in (relay, acme):
        registry.register_connector(
            InstalledConnector(
                item=descriptor.id, plugin=descriptor.id, display_name=descriptor.id.capitalize(), connector=descriptor
            )
        )
    yield
    registry.reset_registry()
