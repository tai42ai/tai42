"""A connector's mounted servers, and the listing of a managed entry's tools.

Every sub-service of every connector is one :class:`MountedServer`, known by its title
(:func:`mounted_title`).

A managed entry (a mounted server's, or a manifest entry that names a connector's sub-service) is
listed with a credential only inside a connection's act, as the act's principal and with the connection
the act is on (:func:`connection_to_list_with`, :func:`list_with_connection`); the answer is kept
(:mod:`~tai42_skeleton.connectors.store.listing_store`). Every other door lists through
:func:`list_entry`: from the kept listing with no request, or with no credential where none is kept. A
listing never refreshes in its own loop and never resolves a connection outside an act.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import mcp.types
from pydantic import ValidationError
from tai42_contract.chosen_name import SERVED_JOIN
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectionFacts, ConnectorRef, ResolvedConnection
from tai42_contract.connectors.providers import ConnectorDescriptor, McpServerDescriptor
from tai42_contract.manifest import MCPServerOwnSettings, TaiMCPConfig
from tai42_kit.model_refusals import refusals_text
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.config.marker_resolution import resolved_document
from tai42_skeleton.connectors.command_entry import CommandServerEntry
from tai42_skeleton.connectors.command_requests import list_command_entry
from tai42_skeleton.connectors.providers.registry import ConnectorEntry
from tai42_skeleton.connectors.runtime.http_status import CREDENTIAL_REFUSED_STATUSES, mcp_http_status
from tai42_skeleton.connectors.runtime.launch import mcp_config_for, resolve_mcp_server
from tai42_skeleton.connectors.runtime.resolver import resolve_named_connection
from tai42_skeleton.connectors.store.listing_store import (
    KeptListing,
    keep_listing,
    listing_store_configured,
    read_kept_listing,
)
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_connection
from tai42_skeleton.connectors.token_injection import managed_auth_of, prepare_managed_request, require_own_server
from tai42_skeleton.manifest.refusals import InvalidManifestError
from tai42_skeleton.manifest.transport import detect_transport
from tai42_skeleton.tool_meta.store import tool_meta_store
from tai42_skeleton.tools.mcp_start import outrun_budget_error
from tai42_skeleton.tools.naming import as_served, connector_server_name, normalized_name

logger = logging.getLogger(__name__)

OpenClient = Callable[[TaiMCPConfig], AbstractAsyncContextManager[Any]]
ListTools = Callable[[Any], Awaitable[list[mcp.types.Tool]]]


class ManagedEntryNeedsConnectionError(Exception):
    """A managed entry with no kept listing whose server answers no request with no credential."""


class ActListingFailedError(Exception):
    """A managed entry's listing inside a connection's act failed; the message names the entry and the connection."""


def act_listing_failure(title: str, connection_id: str, cause: str) -> ActListingFailedError:
    """The failure, for ``cause``, of the listing of ``title`` with the connection ``connection_id``."""
    return ActListingFailedError(f"{title}: the listing with connection {connection_id} failed: {cause}")


@dataclass(frozen=True)
class MountedServer:
    """One sub-service's MCP server as a generation holds it.

    ``connector`` is the registry's entry it is a server of. ``prefix`` is what its tools are served
    under. ``settings`` names its tools by the server's own names, ``!ENV`` markers intact.
    ``kept_tools`` is its kept listing, ``None`` where none is kept, and ``listed_at`` the moment of the one
    read: a listing taken anew that says the same leaves the server equal. ``config`` is the server as an MCP
    entry, its settings under the served names and their markers resolved against the env in force when
    the server is made: it can hold a secret.
    """

    title: str
    connector: ConnectorEntry
    prefix: str
    ref: ConnectorRef
    launch: McpServerDescriptor
    settings: MountedServerSettings
    kept_tools: list[mcp.types.Tool] | None
    listed_at: datetime | None = field(default=None, compare=False)
    config: TaiMCPConfig = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Make ``config`` once: every read of it is of one env."""
        object.__setattr__(self, "config", self._entry())

    def _entry(self) -> TaiMCPConfig:
        settings = _resolved_settings(self.settings, f"the settings of {self.title!r}")
        entry: dict[str, Any] = {
            "title": self.title,
            "include": [self.served_name(name) for name in settings.include],
            "exclude": [self.served_name(name) for name in settings.exclude],
            "extensions": {self.served_name(name): combos for name, combos in settings.extensions.items()},
            "managed": self.ref,
            **settings.model_dump(include=set(MCPServerOwnSettings.model_fields)),
        }
        if self.launch.type == "sandbox":
            return CommandServerEntry(**entry)
        return TaiMCPConfig(**entry, config=mcp_config_for(self.launch))

    def served_name(self, name: str) -> str:
        """The name the server's tool ``name`` is served under."""
        return normalized_name(self.prefix, name)

    def own_name(self, served: str) -> str:
        """The server's own name of the tool served as ``served``.

        Several own names can be served as one: it is the first listed tool's, then the one the settings
        hold. A name of neither is ``served`` less the server's prefix.
        """
        listed = [tool.name for tool in self.kept_tools or []]
        for name in (*listed, *self.settings.include, *self.settings.exclude, *self.settings.extensions):
            if self.served_name(name) == served:
                return name
        return served.removeprefix(as_served(self.prefix) + SERVED_JOIN)


def _resolved_settings(settings: MountedServerSettings, target: str) -> MountedServerSettings:
    """``settings`` with its ``!ENV`` markers resolved; the refusal of one names ``target``, never its value."""
    written = settings.model_dump(mode="json")
    resolved = resolved_document(written, target)
    try:
        return MountedServerSettings.model_validate(resolved)
    except ValidationError as exc:
        refusal = refusals_text(MountedServerSettings, exc, given=written, markers=True)
    # Raised outside the handler: the validation's error quotes the values.
    raise InvalidManifestError(f"{target} are not valid: {refusal}")


def mounted_title(connector: ConnectorDescriptor, sub_service: str) -> str:
    """The title ``connector``'s server of ``sub_service`` is mounted under, unique in the deployment."""
    return connector_server_name(connector.id, sub_service, connector.sub_services)


def mounted_server(
    connector: ConnectorEntry,
    sub_service: str,
    settings: MountedServerSettings | None,
    kept: KeptListing | None,
) -> MountedServer:
    """``connector``'s server of ``sub_service``; with no ``settings`` stored it offers every tool."""
    descriptor = connector.descriptor
    ref = ConnectorRef(connector_id=descriptor.id, sub_service=sub_service)
    return MountedServer(
        title=mounted_title(descriptor, sub_service),
        connector=connector,
        prefix=connector_server_name(connector.name, sub_service, descriptor.sub_services),
        ref=ref,
        launch=resolve_mcp_server(descriptor, sub_service),
        settings=settings or MountedServerSettings(connector_id=ref.connector_id, sub_service=ref.sub_service),
        kept_tools=None if kept is None else kept.tools,
        listed_at=None if kept is None else kept.listed_at,
    )


def mounted_servers_of(
    connector: ConnectorEntry,
    settings: Mapping[tuple[str, str | None], MountedServerSettings],
    kept: Mapping[tuple[str, str], KeptListing],
) -> dict[str, MountedServer]:
    """``connector``'s mounted servers by title.

    ``settings`` are by the connector's id and the sub-service, ``kept`` by the connector's id and the title.
    """
    descriptor = connector.descriptor
    titles = {mounted_title(descriptor, sub_service): sub_service for sub_service in descriptor.sub_services}
    return {
        title: mounted_server(
            connector, sub_service, settings.get((descriptor.id, sub_service)), kept.get((descriptor.id, title))
        )
        for title, sub_service in titles.items()
    }


def served_prefix(servers: Mapping[str, MountedServer], title: str) -> str:
    """The prefix of the server ``title``'s tools: its own where it is one of ``servers``, else its title."""
    server = servers.get(title)
    return title if server is None else server.prefix


def listed_entry_ref(config: TaiMCPConfig) -> ConnectorRef | None:
    """The connector reference of a managed entry of an item's sub-service, or ``None`` for any other entry."""
    ref = config.managed
    return ref if ref is not None and ref.sub_service is not None else None


def needs_connection_text(config: TaiMCPConfig, connector_id: str) -> str:
    """The failed record's text of a managed entry whose server demands a credential and that has no kept listing."""
    return (
        f"{config.title} needs a connection of connector {connector_id}: its tools are listed inside a connect, "
        "a reconnect or a sub-services act of it"
    )


async def _list_with(
    config: TaiMCPConfig, connection: ResolvedConnection, open_client: OpenClient, run: ListTools
) -> list[mcp.types.Tool]:
    if isinstance(config, CommandServerEntry):
        return await list_command_entry(config, connection)
    effective, _meta = prepare_managed_request(config, managed_auth_of(connection), detect_transport(config.config))
    return await _list(effective, open_client, run)


async def _list(config: TaiMCPConfig, open_client: OpenClient, run: ListTools) -> list[mcp.types.Tool]:
    async with open_client(config) as client:
        return await run(client)


def _still_kept(kept: KeptListing, failure: Exception) -> list[mcp.types.Tool]:
    """The tools of the listing that stays bound after the request to its server failed; logged."""
    logger.warning(
        "MCP entry %r: the request with no credential failed (%s); its listing kept at %s stays bound",
        kept.title,
        failure,
        kept.listed_at.isoformat(),
    )
    return kept.tools


async def _keep(
    config: TaiMCPConfig,
    ref: ConnectorRef,
    prefix: str,
    replaced: KeptListing | None,
    tools: list[mcp.types.Tool],
) -> KeptListing:
    """Keep ``tools`` as ``config``'s listing in place of ``replaced``.

    The catalog's overlay rows of each tool the new listing lacks, and of its branches, go first: a
    failure there keeps the old listing, so the next listing finds the tool lacking again.
    """
    # Imported here: it loads the binding package, whose load reads this module.
    from tai42_skeleton.tools.binding.branch import branch_names

    listed = {normalized_name(prefix, tool.name) for tool in tools}
    held = set() if replaced is None else {normalized_name(prefix, tool.name) for tool in replaced.tools}
    for name in sorted(held - listed):
        for row in (name, *sorted(branch_names(name, config.extensions.get(name, [])))):
            await tool_meta_store().delete_meta(row)
    return await keep_listing(config.title, ref.connector_id, tools)


async def list_entry(
    config: TaiMCPConfig, open_client: OpenClient, run: ListTools, *, prefix: str, ask_server: bool
) -> list[mcp.types.Tool]:
    """List ``config``'s tools, served under ``prefix``, at a door outside a connection's act, with no credential.

    Any entry but a managed one is asked as it is. A managed entry with a kept listing answers it with
    no request, unless ``ask_server`` (the reload doors): then the server is asked, an answer replaces
    the kept listing, and any failure, a start that outruns its budget among them, leaves the kept
    listing as the answer (logged). With none kept
    the server is asked: an answer is kept; a 401 or 403 raises
    :class:`ManagedEntryNeedsConnectionError`; any other failure is raised as it is. A command server
    runs only for a connection, so it is never asked here: with none kept it raises that. With no store
    configured nothing is kept or read (no connection exists either).
    """
    ref = listed_entry_ref(config)
    if ref is None:
        return await _list(config, open_client, run)
    store = listing_store_configured()
    kept = await read_kept_listing(config.title) if store else None
    command_server = isinstance(config, CommandServerEntry)
    if kept is not None and (command_server or not ask_server):
        return kept.tools
    if command_server:
        raise ManagedEntryNeedsConnectionError(needs_connection_text(config, ref.connector_id))
    try:
        tools = await _list(config, open_client, run)
    except asyncio.CancelledError:
        outrun = outrun_budget_error()
        if kept is None or outrun is None:
            raise
        return _still_kept(kept, outrun)
    except Exception as exc:
        if kept is not None:
            return _still_kept(kept, exc)
        if mcp_http_status(exc) in CREDENTIAL_REFUSED_STATUSES:
            raise ManagedEntryNeedsConnectionError(needs_connection_text(config, ref.connector_id)) from exc
        raise
    if store:
        await _keep(config, ref, prefix, kept, tools)
    return tools


async def _named_connection(connection_id: str, principal: str | None) -> ResolvedConnection:
    if principal is None:
        raise ConnectionRefusedByResolverError(
            "a connection's listing refuses to resolve a connection with no execution identity bound"
        )
    return await resolve_named_connection(connection_id, principal)


async def connection_to_list_with(
    config: TaiMCPConfig, connection_id: str, principal: str | None
) -> ResolvedConnection:
    """Inside a connection's act: the connection ``connection_id``, handed out to list ``config`` as ``principal``.

    It is handed out as a named one (the principal's own or the deployment's shared one, under the state
    rule). A refusal, of an entry that is not its connector's own server among them, raises
    :class:`ActListingFailedError` chained to it.
    """
    if listed_entry_ref(config) is None:
        raise ValueError(f"MCP entry {config.title!r} is not a managed entry of a sub-service")
    try:
        require_own_server(config)
        return await _named_connection(connection_id, principal)
    except Exception as exc:
        raise act_listing_failure(config.title, connection_id, error_text(exc)) from exc


def listed_state(connection: ResolvedConnection | ConnectionFacts) -> tuple[datetime, frozenset[str]]:
    """What of ``connection`` a listing is made with: which credential, and the sub-services it enables.

    A refresh of an access token leaves it; a connect, a reconnect and a sub-services change do not.
    """
    return connection.credential_written_at, frozenset(connection.enabled_sub_services)


async def connection_change(connection: ResolvedConnection) -> str | None:
    """What became of ``connection`` since it was handed out, or ``None`` where a listing with it still stands."""
    try:
        stored = await load_connection(connection.id, durable=True)
    except ConnectionNotFoundError:
        return "the connection was disconnected meanwhile"
    return None if listed_state(stored.facts) == listed_state(connection) else "the connection was changed meanwhile"


async def list_with_connection(
    config: TaiMCPConfig,
    connection: ResolvedConnection,
    open_client: OpenClient,
    run: ListTools,
    *,
    prefix: str,
    outdated: Callable[[], Awaitable[str | None]],
) -> KeptListing:
    """List the managed entry ``config`` with ``connection``, handed out by its act; keep the answer.

    Its tools are served under ``prefix``. The connection is placed on the request as the entry's
    transport takes it; a stdio entry's OAuth token travels on a call's ``_meta`` alone, so its listing
    carries none. ``outdated`` says, once the server has answered, why the answer stands no more, or
    ``None``; an outdated answer is not kept. That and any failure — the server unreachable or refusing
    the credential, the answer not kept — raise :class:`ActListingFailedError`.
    """
    ref = listed_entry_ref(config)
    if ref is None:
        raise ValueError(f"MCP entry {config.title!r} is not a managed entry of a sub-service")
    try:
        tools = await _list_with(config, connection, open_client, run)
        reason = await outdated()
        kept = None
        if reason is None:
            kept = await _keep(config, ref, prefix, await read_kept_listing(config.title), tools)
    except Exception as exc:
        raise act_listing_failure(config.title, connection.id, error_text(exc)) from exc
    if kept is None:
        raise ActListingFailedError(
            f"{config.title}: the listing with connection {connection.id} was not kept: {reason}"
        )
    logger.info(
        "connectors: managed entry %r listed with connection %s: %d tools kept",
        config.title,
        connection.id,
        len(kept.tools),
    )
    return kept
