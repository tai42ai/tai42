"""The listing of a managed entry's tools: from its kept listing, with no credential, or with a connection.

A managed entry (one per item and sub-service) is listed with a credential only inside a connection's
act, as the act's principal and with the connection the act is on (:func:`list_with_connection`); the
answer is kept (:mod:`~tai42_skeleton.connectors.store.listing_store`). Every other door lists through
:func:`list_entry`: from the kept listing with no request, or with no credential where none is kept. A
listing never refreshes in its own loop and never resolves a connection outside an act.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import mcp.types
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectorRef
from tai42_contract.manifest import TaiMCPConfig

from tai42_skeleton.connectors.runtime.http_status import mcp_http_status
from tai42_skeleton.connectors.runtime.resolver import resolve_named_connection
from tai42_skeleton.connectors.store.listing_store import (
    KeptListing,
    keep_listing,
    listing_store_configured,
    read_kept_listing,
)
from tai42_skeleton.connectors.token_injection import managed_auth_of, prepare_managed_request, require_own_server
from tai42_skeleton.manifest.transport import detect_transport
from tai42_skeleton.runs.recorded_values import error_text

logger = logging.getLogger(__name__)

OpenClient = Callable[[TaiMCPConfig], AbstractAsyncContextManager[Any]]
ListTools = Callable[[Any], Awaitable[list[mcp.types.Tool]]]

# The HTTP statuses of a server refusing a request for want of a credential.
_REFUSED_STATUSES = frozenset({401, 403})


class ManagedEntryNeedsConnectionError(Exception):
    """A managed entry with no kept listing whose server refused the request with no credential."""


class ActListingFailedError(Exception):
    """A managed entry's listing inside a connection's act failed; the message names the entry and the connection."""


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


async def _list(config: TaiMCPConfig, open_client: OpenClient, run: ListTools) -> list[mcp.types.Tool]:
    async with open_client(config) as client:
        return await run(client)


async def list_entry(
    config: TaiMCPConfig, open_client: OpenClient, run: ListTools, *, ask_server: bool
) -> list[mcp.types.Tool]:
    """List ``config``'s tools at a door outside a connection's act, sending no credential.

    Any entry but a managed one is asked as it is. A managed entry with a kept listing answers it with
    no request, unless ``ask_server`` (the reload doors): then the server is asked, an answer replaces
    the kept listing, and any failure leaves the kept listing as the answer (logged). With none kept
    the server is asked: an answer is kept; a 401 or 403 raises
    :class:`ManagedEntryNeedsConnectionError`; any other failure is raised as it is. With no store
    configured nothing is kept or read (no connection exists either).
    """
    ref = listed_entry_ref(config)
    if ref is None:
        return await _list(config, open_client, run)
    store = listing_store_configured()
    kept = await read_kept_listing(config.title) if store else None
    if kept is not None and not ask_server:
        return kept.tools
    try:
        tools = await _list(config, open_client, run)
    except Exception as exc:
        if kept is not None:
            logger.warning(
                "MCP entry %r: the request with no credential failed (%s); its listing kept at %s stays bound",
                config.title,
                exc,
                kept.listed_at.isoformat(),
            )
            return kept.tools
        if mcp_http_status(exc) in _REFUSED_STATUSES:
            raise ManagedEntryNeedsConnectionError(needs_connection_text(config, ref.connector_id)) from exc
        raise
    if store:
        await keep_listing(config.title, ref.connector_id, tools)
    return tools


async def list_with_connection(
    config: TaiMCPConfig, connection_id: str, principal: str | None, open_client: OpenClient, run: ListTools
) -> KeptListing:
    """Inside a connection's act: list the managed entry ``config`` as ``principal`` with ``connection_id``; keep it.

    The connection is handed out as a named one (the principal's own or the deployment's shared one,
    under the state rule) and placed on the request as the entry's transport takes it; a stdio
    entry's OAuth token travels on a call's ``_meta`` alone, so its listing carries none. Any failure
    — the connection refused, the server unreachable or refusing the credential, the answer not kept
    — raises :class:`ActListingFailedError` chained to it.
    """
    ref = listed_entry_ref(config)
    if ref is None:
        raise ValueError(f"MCP entry {config.title!r} is not a managed entry of a sub-service")
    try:
        kept = await _list_and_keep(config, ref, connection_id, principal, open_client, run)
    except Exception as exc:
        raise ActListingFailedError(
            f"{config.title}: the listing with connection {connection_id} failed: {error_text(exc)}"
        ) from exc
    logger.info(
        "connectors: managed entry %r listed with connection %s: %d tools kept",
        config.title,
        connection_id,
        len(kept.tools),
    )
    return kept


async def _list_and_keep(
    config: TaiMCPConfig,
    ref: ConnectorRef,
    connection_id: str,
    principal: str | None,
    open_client: OpenClient,
    run: ListTools,
) -> KeptListing:
    if principal is None:
        raise ConnectionRefusedByResolverError(
            "a connection's listing refuses to resolve a connection with no execution identity bound"
        )
    require_own_server(config)
    auth = managed_auth_of(await resolve_named_connection(connection_id, principal))
    effective, _meta = prepare_managed_request(config, auth, detect_transport(config.config))
    return await keep_listing(config.title, ref.connector_id, await _list(effective, open_client, run))
