"""Auto-reset every cached settings accessor between tests so a
``monkeypatch.setenv`` in one test can't bleed into the next via a cached value.

Does not undo the import-time constant capture in
``tools/adapters/mcp_tool_to_func.py`` — that needs a re-import, out of scope here.

Also binds the process app singleton to the ``tai42_app`` contract handle before
the test modules are imported: the router modules (imported by
``test_universal_webhook``) register their routes through the handle at import
time, exactly as external plugins do, and the runtime imports them only after
``start()`` binds the handle.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance

tai42_app.bind(instance.build_app())


@pytest.fixture(autouse=True)
def _reset_settings_caches_between_tests() -> Iterator[None]:
    reset_all_settings()
    yield
    reset_all_settings()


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
                item=descriptor.id, cardinality="one", display_name=descriptor.id.capitalize(), connector=descriptor
            )
        )
    yield
    registry.reset_registry()
