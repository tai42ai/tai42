"""The fake tool item that uses the connector of the fake channel item connected on its own page.

Its tools declare the ``connection`` argument the platform adds for a ``many`` connector. One answers
what credential its call was given, fingerprints alone; the other says the service refused that
credential. Registers at import via ``@tai42_app.tools.tool``."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.connectors.call import call_connection

from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.tools.connector import connection_view


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_external_credential_in_hand() -> dict:
    """The connection of ``e2e_external`` this call received, with its access token's fingerprint where it has one."""
    token = call_connection().credential.access_token
    return {**connection_view(), "access_token": None if token is None else fingerprint(token.get_secret_value())}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_external_credential_refused(text: str) -> dict:
    """Write that the service refused the credential of the connection this call received, ``text`` its cause."""
    connection = call_connection()
    await tai42_app.connectors.write_error(connection.id, text)
    return {"written": connection.id}
