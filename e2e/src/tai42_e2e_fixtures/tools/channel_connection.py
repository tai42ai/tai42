"""The fake tool item that uses the fake channel item's ``many`` connector by ``uses_connector``.

Its tools declare the ``connection`` argument the platform adds for a ``many`` connector; a call
naming one receives that connection, a call naming none receives the one usable connection. Registers
at import via ``@tai42_app.tools.tool``."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_e2e_fixtures.tools.connector import connection_view


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_channel_connection_in_hand() -> dict:
    """The connection of ``e2e_chan`` this call received."""
    return connection_view()
