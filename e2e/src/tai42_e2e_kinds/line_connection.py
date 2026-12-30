"""The fake tool item that uses the connector of the line channel.

Its tool declares the ``connection`` argument the platform adds for a ``many`` connector. It answers which line its
call was given and records a fingerprint of the credential, which its answer never holds. Registers at import via
``@tai42_app.tools.tool``."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.connectors.call import call_connection

from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.line_steps import tool_credential_key
from tai42_e2e_fixtures.probe_record import push_probe_record
from tai42_e2e_kinds.names import LINE_FIELD


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_line_account() -> dict:
    """The account identity and the details of the line this call received."""
    connection = call_connection()
    credential = connection.credential.fields[LINE_FIELD].get_secret_value()
    await push_probe_record(
        tool_credential_key(str(connection.account_identity)),
        {"connection_id": connection.id, "credential": fingerprint(credential)},
    )
    return {"account_identity": connection.account_identity, "details": connection.details}
