"""A tool call and a listing of a mounted command server, asked with its connector's record as it stands then."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal

import mcp.types
from pydantic import SecretStr
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.connectors.providers import McpServerDescriptor
from tai42_contract.errors import ClientDisconnectedError

from tai42_skeleton.connectors.command_entry import CommandServerEntry
from tai42_skeleton.connectors.command_server.asking import (
    CommandServer,
    CommandServerAsking,
    ConnectionAsking,
    OwnerAsking,
)
from tai42_skeleton.connectors.command_server.refusals import CommandServerRefusedError
from tai42_skeleton.connectors.entry_settings import entry_settings
from tai42_skeleton.connectors.store.listing_store import read_kept_listing
from tai42_skeleton.connectors.structured_errors import extract_connector_error_payload, is_token_expired
from tai42_skeleton.connectors.token_injection import (
    ManagedAuth,
    McpDispatchError,
    TokenExpired,
    auth_to_send,
    connection_served,
    failure_kind,
    managed_auth_of,
    require_managed,
    with_token_refresh,
)

#: The moment of the kept listing of a server never listed.
_NEVER_LISTED: Final = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True, kw_only=True)
class CommandServerRecord:
    """What the record of a command server's connector says of it.

    ``launch`` is what the server is started from. ``session`` is whose session it runs in: the owner's of
    the ``connection`` a call is served, or the record ``owner``'s. ``profile`` names its sandbox profile,
    ``None`` for the deployment's default. ``prepared``, ``connectors``, ``variables`` and the key are read
    in the owner's session alone, as :class:`~tai42_skeleton.connectors.command_server.asking.OwnerAsking` takes them.
    """

    type_id: str
    display_name: str
    owner: str
    launch: McpServerDescriptor
    profile: str | None = None
    session: Literal["connection", "owner"] = "connection"
    prepared: Mapping[str, str] = field(default_factory=dict)
    connectors: Sequence[str] = ()
    variables: Sequence[str] = ()
    runs_as: str | None = None
    runs_as_fingerprint: str | None = None


type ReadCommandServerRecord = Callable[[str], Awaitable[CommandServerRecord]]

_read_record: ReadCommandServerRecord | None = None


def register_command_server_records(read: ReadCommandServerRecord) -> None:
    """Have ``read`` answer the record of a command server's connector, by the connector's id, at each request."""
    global _read_record
    _read_record = read


async def _asking(config: CommandServerEntry, connection: ResolvedConnection, auth: ManagedAuth) -> CommandServerAsking:
    """What a request of ``config`` served ``connection``, its credential ``auth``, is asked with now."""
    if _read_record is None:
        raise RuntimeError(f"nothing reads the record of command server {config.title!r}: no reader is registered")
    connector_id = require_managed(config).connector_id
    record = await _read_record(connector_id)
    settings = entry_settings(config)
    server = CommandServer(
        title=config.title,
        connector_id=connector_id,
        type_id=record.type_id,
        display_name=record.display_name,
        owner=record.owner,
        launch=record.launch,
        profile=record.profile,
        call_timeout_seconds=settings.call_timeout_seconds,
        probe_timeout_seconds=settings.probe_timeout_seconds,
    )
    if record.session == "owner":
        kept = await read_kept_listing(config.title)
        return OwnerAsking(
            server=server,
            listed_at=_NEVER_LISTED if kept is None else kept.listed_at,
            prepared=record.prepared,
            connectors=record.connectors,
            variables=record.variables,
            runs_as=record.runs_as,
            runs_as_fingerprint=record.runs_as_fingerprint,
        )
    return ConnectionAsking(
        server=server,
        person=connection.owner,
        connection_id=connection.id,
        credential_written_at=connection.credential_written_at,
        access_token=None if auth.access_token is None else SecretStr(auth.access_token),
        env={name: SecretStr(value) for name, value in auth.env.items()},
    )


async def call_command_entry(
    config: CommandServerEntry, tool_name: str, arguments: Mapping[str, Any], *, connection: str | None = None
) -> mcp.types.CallToolResult:
    """Call ``config``'s tool ``tool_name`` with the call's connection; ``connection`` is the one the call names.

    A refusal before the call ran (:class:`CommandServerRefusedError`), a start that outlasts the wait
    (:class:`~tai42_skeleton.tools.mcp_start.McpStartPending`) and a lost or unreachable server
    (:class:`ClientDisconnectedError`) are raised as they are; any other failure of the request as
    :class:`McpDispatchError`. A tool that answers its access token expired has run: the token is
    refreshed for the next call and this one raises
    :class:`~tai42_skeleton.connectors.runtime.refresh.ConnectorAuthExpiredError`.
    """
    # Imported here: the command server's processes run through the app, and it and the tools import this module.
    from tai42_skeleton.connectors.command_server.doors import call_command_server
    from tai42_skeleton.tools.mcp_start import McpStartPending

    served = await connection_served(config, connection=connection)

    async def once(auth: ManagedAuth) -> mcp.types.CallToolResult | TokenExpired:
        asking = await _asking(config, served, auth)
        try:
            result = await call_command_server(asking, tool_name, arguments)
        except (ClientDisconnectedError, CommandServerRefusedError, McpStartPending):
            raise
        except Exception as exc:
            raise McpDispatchError(config.title, tool_name, failure_kind(exc)) from exc
        if auth.access_token is not None and is_token_expired(extract_connector_error_payload(result)):
            return TokenExpired(None)
        return result

    return await with_token_refresh(config, auth_to_send(config, served), once)


async def list_command_entry(config: CommandServerEntry, connection: ResolvedConnection) -> list[mcp.types.Tool]:
    """List ``config``'s tools with ``connection``, waiting its server's start out."""
    # Imported here: the command server's processes run through the app, which imports this module.
    from tai42_skeleton.connectors.command_server.doors import list_command_server

    return await list_command_server(await _asking(config, connection, managed_auth_of(connection)))
