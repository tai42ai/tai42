"""The record of a custom connector as its command server's requests read it.

Importing the module registers the read with those requests.
"""

from __future__ import annotations

from tai42_contract.connectors.errors import ConnectorOutOfReachError

from tai42_skeleton.connectors.command_requests import CommandServerRecord, register_command_server_records
from tai42_skeleton.connectors.custom.descriptor import SUB_SERVICE_ID
from tai42_skeleton.connectors.custom.record import names_held
from tai42_skeleton.connectors.custom.store import read_custom_connector
from tai42_skeleton.connectors.custom.validation import declared_type
from tai42_skeleton.connectors.runtime.launch import resolve_mcp_server


async def read_command_server_record(connector_id: str) -> CommandServerRecord:
    """The record of ``connector_id`` as it stands now; one no longer there raises ``ConnectorOutOfReachError``."""
    record = await read_custom_connector(connector_id)
    if record is None:
        raise ConnectorOutOfReachError(connector_id)
    connector_type = declared_type(record.name, record.type)
    return CommandServerRecord(
        type_id=record.type,
        display_name=record.display_name,
        owner=record.owner,
        launch=resolve_mcp_server(connector_type.compile(record), SUB_SERVICE_ID),
        profile=record.sandbox_profile,
        session=connector_type.session,
        prepared=record.prepared,
        connectors=tuple(names_held(record, connector_type, "connectors")),
        variables=tuple(names_held(record, connector_type, "variables")),
        runs_as=record.runs_as,
        runs_as_fingerprint=record.runs_as_fingerprint,
    )


register_command_server_records(read_command_server_record)

__all__ = ["read_command_server_record"]
