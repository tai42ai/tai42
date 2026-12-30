"""What a call carries to a command server in ``_meta``, beside its arguments."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ResolvedConnection

from tai42_skeleton.access_control.management import principal_display_name
from tai42_skeleton.connectors.command_server.asking import CommandServer, CommandServerAsking, ConnectionAsking
from tai42_skeleton.connectors.command_server.meta_keys import (
    CALL_ID_KEY,
    CALL_SECONDS_KEY,
    OWNER_CONNECTIONS_KEY,
    OWNER_VARIABLES_KEY,
)
from tai42_skeleton.connectors.providers.registry import get_connector
from tai42_skeleton.connectors.runtime.refresh import ConnectorConnectionError
from tai42_skeleton.connectors.runtime.resolver import resolve_own_connection
from tai42_skeleton.connectors.settings import connector_adapter_settings
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.variables.resolve import resolve_variables


async def call_meta(asking: CommandServerAsking) -> dict[str, Any] | None:
    """The ``_meta`` of one call of ``asking``, read as the records stand now; ``None`` for a call that carries none.

    In a connection's session it is the connection's access token, where it has one. In the owner's it
    is the owner's private connections and variables the server names, the call's id and the seconds it
    may take. A connector or a variable that serves the owner nothing raises
    :class:`~tai42_skeleton.operations.errors.ConflictError` naming it.
    """
    if isinstance(asking, ConnectionAsking):
        if asking.access_token is None:
            return None
        return {connector_adapter_settings().meta_token_key: asking.access_token.get_secret_value()}
    server = asking.server
    return {
        OWNER_CONNECTIONS_KEY: await _owner_connections(server, asking.connectors),
        OWNER_VARIABLES_KEY: await resolve_variables(asking.variables, owner=server.owner, reader=server.display_name),
        CALL_ID_KEY: uuid.uuid4().hex,
        CALL_SECONDS_KEY: server.call_timeout_seconds,
    }


async def _owner_connections(server: CommandServer, connector_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    given: dict[str, dict[str, Any]] = {}
    for connector_id in connector_ids:
        try:
            given[connector_id] = _credential(await resolve_own_connection(connector_id, server.owner))
        except (ConnectionRefusedByResolverError, ConnectorConnectionError) as exc:
            raise ConflictError(
                f"{server.display_name} cannot use {connector_id}: {await _unserved(connector_id, server.owner)}"
            ) from exc
    return given


async def _unserved(connector_id: str, owner: str) -> str:
    try:
        get_connector(connector_id)
    except KeyError:
        return "does not exist (deleted)"
    return f"{await principal_display_name(owner)} has no usable connection for it"


def _credential(resolved: ResolvedConnection) -> dict[str, Any]:
    """The connection's access token, else its fields by their key."""
    credential = resolved.credential
    if credential.access_token is not None:
        return {"access_token": credential.access_token.get_secret_value()}
    return {"fields": {key: value.get_secret_value() for key, value in credential.fields.items()}}
