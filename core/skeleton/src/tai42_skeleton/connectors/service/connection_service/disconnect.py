"""Remove a connection under its connection lock: best-effort vendor revoke, then delete the record.

Two doors remove a connection: the owner's disconnect, and a slot claim's purge of its owner's lapsed
holder of the slot it claims. :func:`remove_connection` is the one removal both run;
:func:`revoke_held_grant` is the one revocation of the grant a record holds — the removal's, a
reconnect's when it re-makes the connection under another way, and the share's when it replaces the
deployment's shared connection.
"""

from __future__ import annotations

import logging

from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.models import ConnectionRecord, VendorRevocation
from tai42_contract.connectors.service import DisconnectResult
from tai42_contract.connectors.store import ConnectionSlot

from tai42_skeleton.connectors.oauth import authorization
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError
from tai42_skeleton.connectors.service import connection_service as _svc

logger = logging.getLogger(__name__)

_VENDOR_REVOCATION: dict[str, VendorRevocation] = {"success": "revoked", "failed": "failed", "skipped": "skipped"}


async def revoke_held_grant_returning_vendor_revocation(record: ConnectionRecord) -> VendorRevocation | None:
    """Revoke at the vendor the grant ``record`` holds and return the record's resulting ``vendor_revocation``.

    A record holding no grant sends nothing and keeps the ``vendor_revocation`` it holds.
    """
    outcome = await revoke_held_grant(record)
    if outcome is None:
        return record.vendor_revocation
    return _VENDOR_REVOCATION[outcome.outcome]


async def disconnect(*, connection_id: str) -> DisconnectResult:
    """Disconnect a connection: best-effort vendor revoke of its grant, then purge the record.

    Runs under the connection lock so an in-flight reconnect or refresh (which write the record
    under the same lock) cannot write the record back after this disconnect purged it.
    """
    async with _svc.connection_lock(connection_id):
        # Cleanup must reach an EXPIRED connection too: a lapsed session is served by no read, so load
        # with include_expired (serving reads keep filtering).
        record = await _svc.load_record(connection_id, include_expired=True)
        # "the owner clicked Disconnect" revokes access even if a peer just wrote new tokens.
        outcome = await remove_connection(record)

    return DisconnectResult(
        connection_id=connection_id,
        upstream_revoke_outcome=outcome.outcome,
        upstream_revoke_status=outcome.http_status,
    )


async def remove_connection(record: ConnectionRecord) -> oauth_client.RevokeOutcome:
    """Revoke ``record``'s grant at the vendor, best-effort, then delete its stored record.

    Runs under the record's connection lock, which the caller holds. A record holding no grant — a
    ``form`` one, or a revoked one whose tokens are gone — sends nothing (``skipped``). The delete
    frees the record's slot and ends its service; the revoke cannot be retried once the record is
    gone, so its outcome is the caller's to answer or to log.
    """
    outcome = await revoke_held_grant(record)
    await _svc.token_store().delete(record.connection_id)
    return outcome if outcome is not None else oauth_client.RevokeOutcome(outcome="skipped")


async def purge_lapsed_slot_holder(slot: ConnectionSlot, *, claimant: str) -> None:
    """Remove the lapsed connection holding the private ``slot`` that ``claimant``'s write claims, under its lock.

    A lapsed holder is served by no read, so the private slot it holds is free to every write of
    another record of its owner's as their private connection; its removal is the owner's
    disconnect (:func:`remove_connection`): the grant revoked at the vendor, then the record
    deleted. A live holder stays: the write meets the slot's index and answers its ``409``; the
    claimant holding the slot itself claims nothing. The claim is correct on the delete alone — the
    slot is free and no record serves the grant any more — and a lapsed grant's token may already be
    dead at the vendor, so a ``failed`` revoke does not stop the removal: the WARNING naming the
    connection and its connector is the platform's one trace of a grant it could not revoke.
    """
    holder = await _svc.token_store().slot_holder(slot)
    if holder is None or not holder.lapsed or holder.connection_id == claimant:
        return
    connection_id = holder.connection_id
    async with _svc.connection_lock(connection_id):
        # Under the lock the holder is settled: a write-back in flight has landed and reset its
        # session, or the row is as it was. Only a holder still lapsed is removed.
        if await _svc.token_store().slot_holder(slot) != holder:
            return
        record = await _svc.load_record(connection_id, include_expired=True)
        outcome = await remove_connection(record)
    logger.warning(
        "connectors: connection %s of %s had lapsed; its grant at the vendor: %s; purged for its owner's write of %s",
        connection_id,
        slot.connector_id,
        outcome.outcome,
        claimant,
    )


async def revoke_held_grant(record: ConnectionRecord) -> oauth_client.RevokeOutcome | None:
    """Revoke at the vendor the grant ``record`` holds (:func:`revoke_grant`); a record holding none sends nothing.

    ``None`` is the answer where nothing was sent: a ``form`` record, or a revoked one whose tokens
    are gone (``ConnectionRecord.holds_grant``).
    """
    if not record.holds_grant:
        return None
    return await revoke_grant(record)


async def revoke_grant(record: ConnectionRecord) -> oauth_client.RevokeOutcome:
    """Best-effort revoke of the grant a record holds at the vendor; a refusal raises nothing, so the write runs.

    The record holds a grant (:func:`revoke_held_grant` sends only such a record). The token
    revoked is the refresh token when the record has one, else the access token, sent to the
    revocation endpoint of the authorization server the grant is bound to with the grant's
    client. When the grant no longer belongs to what the sign-in names, or its authorization or
    client cannot be resolved, nothing is sent and the outcome is ``failed``; a connector no
    installed item ships, or no revocation endpoint, is ``skipped``.
    """
    connection_id = record.connection_id
    token_secret = record.refresh_token or record.access_token
    if token_secret is None:
        raise ValueError(f"connection {connection_id} holds no grant to revoke")
    try:
        descriptor = _svc.get_connector(record.connector_id).connector
    except KeyError:
        logger.warning(
            "connectors: connector %r of connection %s is not installed; skipping the vendor revoke",
            record.connector_id,
            connection_id,
        )
        return oauth_client.RevokeOutcome(outcome="skipped")
    try:
        target = await authorization.resolve_for_grant(descriptor, record.grant)
        # A declared sign-in's revoke sends only the token, so it needs no client.
        client = (
            await authorization.resolve_client(descriptor, target.resolved, client_id=target.client_id)
            if target.resolved.guarded
            else None
        )
    except (authorization.GrantUnservableError, OAuthDiscoveryError, ConnectorClientRequiredError) as exc:
        logger.warning(
            "connectors: not revoking the grant of connection %s at the vendor (%s: %s)",
            connection_id,
            type(exc).__name__,
            exc,
        )
        return oauth_client.RevokeOutcome(outcome="failed")
    return await oauth_client.revoke(
        descriptor=descriptor, resolved=target.resolved, client=client, token=token_secret.get_secret_value()
    )
