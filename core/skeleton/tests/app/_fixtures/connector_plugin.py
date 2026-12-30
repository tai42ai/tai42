"""Fixture connector-plugin module.

Mirrors a module that registers an installed connector at import time: it calls
``tai42_app.connectors.register_connector(entry)``. Listed in a manifest module list so
every ``start()`` / reload re-imports it and re-runs the registration — the case that
crashes a reload unless the connector registry is reset first.
"""

from tai42_contract.app import tai42_app
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorDescriptor,
    ConnectorWay,
    McpServerDescriptor,
    SubServiceDescriptor,
    WayCredential,
)

CONNECTOR_ID = "fixture_conn"

tai42_app.connectors.register_connector(
    InstalledConnector(
        item=CONNECTOR_ID,
        plugin=CONNECTOR_ID,
        display_name="Fixture Connector",
        connector=ConnectorDescriptor(
            id=CONNECTOR_ID,
            category="data",
            ways=[
                ConnectorWay(
                    id="key",
                    label="Key",
                    credential=WayCredential(
                        kind="form", fields=[ConfigFieldSpec(key="token", label="Token", target="header")]
                    ),
                )
            ],
            sub_services={
                "main": SubServiceDescriptor(
                    id="main",
                    display_name="Main",
                    mcp_server=McpServerDescriptor(type="http", url="https://fixture.test/mcp"),
                ),
            },
        ),
    )
)
