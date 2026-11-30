"""Probes of the connection store and the resolver, in the process that serves the call.

``e2e_resolve_connection`` drives the real resolver (freshness gate, refresh under the connection
lock, compare-and-set write-back) for the acting principal, so two concurrent calls across replicas
read one upstream refresh. ``e2e_age_connection_token`` and ``e2e_connection_grant`` move and read a
stored record's facts, never a token. Registers at import via ``@tai42_app.tools.tool``."""

from __future__ import annotations

import os

from tai42_contract.app import tai42_app


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_resolve_connection(connector_id: str = "e2e_idp") -> dict:
    """Resolve the acting principal's connection of ``connector_id`` in this process."""
    from tai42_skeleton.access_control.user import acting_principal
    from tai42_skeleton.connectors.runtime.resolver import resolve_connection

    resolved = await resolve_connection(connector_id, acting_principal())
    return {"resolved": resolved.id, "pid": os.getpid()}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_age_connection_token(connection_id: str, seconds_ago: int = 60) -> dict:
    """Move the STORED access-token expiry of ``connection_id`` ``seconds_ago`` into the past.

    The token itself, and the sign-in service's own record of it, are untouched: the platform
    believes its token expired, so its next use refreshes it. Written with the store's
    compare-and-set on the blob it read; a lost race raises."""
    from datetime import UTC, datetime, timedelta

    from tai42_skeleton.connectors.service.connection_service.persist import _persist
    from tai42_skeleton.connectors.store.persistence import load_record_with_blob

    record, blob = await load_record_with_blob(connection_id)
    aged = record.model_copy(update={"access_token_expires_at": datetime.now(UTC) - timedelta(seconds=seconds_ago)})
    # A lost compare-and-set raises ConcurrentConnectionUpdateError.
    await _persist(aged, expected_blob=blob)
    return {"aged": True}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_connection_grant(connection_id: str) -> dict:
    """Read the stored grant facts of ``connection_id``: never a token, only what the grant records.

    ``grant`` is ``None`` for a ``form`` connection, else its ``issuer``, ``resource`` and
    ``client_id``; ``access_token_expires_at`` is the stored expiry (ISO 8601) or ``None``;
    ``has_refresh_token`` says whether one is stored; ``state`` and ``vendor_revocation`` as recorded.
    """
    from tai42_skeleton.connectors.store.persistence import load_record_with_blob

    record, _ = await load_record_with_blob(connection_id)
    expires_at = record.access_token_expires_at
    return {
        "grant": None if record.grant is None else record.grant.model_dump(mode="json"),
        "access_token_expires_at": None if expires_at is None else expires_at.isoformat(),
        "has_refresh_token": record.refresh_token is not None,
        "state": record.state,
        "vendor_revocation": record.vendor_revocation,
    }
