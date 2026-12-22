"""The fake connector tool item: its tools receive the call's connection of the connector it ships.

The manifest's ``tools`` row of this module names the connector ``e2e_tool``; each tool reads the
connection the platform resolved for the acting principal (``call_connection()``) and answers what a
scenario asserts — never a secret, only a fingerprint of each field. Registers at import via
``@tai42_app.tools.tool``."""

from __future__ import annotations

import hashlib

from tai42_contract.app import tai42_app
from tai42_contract.connectors.call import call_connection


def connection_view() -> dict:
    """The call's connection as a scenario reads it: its id, connector, way, shared mark and field fingerprints."""
    connection = call_connection()
    return {
        "id": connection.id,
        "connector_id": connection.connector_id,
        "way": connection.way,
        "shared": connection.shared,
        "fields": {
            key: hashlib.sha256(value.get_secret_value().encode()).hexdigest()[:12]
            for key, value in connection.credential.fields.items()
        },
    }


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_connection_in_hand() -> dict:
    """The connection of ``e2e_tool`` this call received, as :func:`connection_view` reads it."""
    return connection_view()
