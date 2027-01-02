"""Let go at its service of the credential a connection holds.

By the connector's ``revoke`` step where its plugin registered one, else by the revocation of an
``oauth`` grant. A lapsed connection holding a slot another write claims is purged, its grant revoked
without the step.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.models import ConnectionRecord, VendorRevocation
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.connectors.steps import RevokeStep
from tai42_contract.connectors.store import ConnectionSlot, StoredConnection

from tai42_skeleton.connectors.connection_steps import connection_steps
from tai42_skeleton.connectors.oauth import authorization, crypto
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError
from tai42_skeleton.connectors.providers.registry import get_connector
from tai42_skeleton.connectors.store.client_store import StoredClientRow
from tai42_skeleton.connectors.store.persistence import open_record
from tai42_skeleton.connectors.store.redis_pg import token_store

logger = logging.getLogger(__name__)

_VENDOR_REVOCATION: dict[str, VendorRevocation] = {"success": "revoked", "failed": "failed", "skipped": "skipped"}


@dataclass(frozen=True)
class LettingGo:
    """What lets go of a connector's connections: its declaration, its ``revoke`` step and its stored clients.

    ``descriptor`` is ``None`` where no such connector stands; ``clients`` is ``None`` where they
    are read from the client store as they are needed.
    """

    descriptor: ConnectorDescriptor | None
    revoke: RevokeStep | None
    clients: Sequence[StoredClientRow] | None = None


def letting_go_of(connector_id: str) -> LettingGo:
    """What lets go of the connections of ``connector_id`` as it stands now."""
    try:
        descriptor = get_connector(connector_id).descriptor
    except KeyError:
        descriptor = None
    return LettingGo(descriptor=descriptor, revoke=connection_steps(connector_id).revoke)


def vendor_revocation_of(outcome: oauth_client.RevokeOutcome) -> VendorRevocation:
    """``outcome`` as a connection's ``vendor_revocation`` says it."""
    return _VENDOR_REVOCATION[outcome.outcome]


async def purge_lapsed_slot_holder(slot: ConnectionSlot, *, claimant: str) -> None:
    """Delete the lapsed connection holding the private ``slot`` that ``claimant``'s write claims; revoke its grant.

    A lapsed holder is served by no read, so the slot it holds is free to every write of another
    record of its owner's; a live holder stays, and the write meets the slot's index. The connector's
    ``revoke`` step does not run. A lapsed grant's token may already be dead at the vendor, so a
    ``failed`` revoke stops nothing: the WARNING is the platform's one trace of a grant it could not
    revoke.
    """
    lapsed = await token_store().delete_lapsed_slot_holder(slot, claimant=claimant)
    if lapsed is None:
        return
    outcome = await let_go(lapsed, dataclasses.replace(letting_go_of(slot.connector_id), revoke=None))
    logger.warning(
        "connectors: connection %s of %s had lapsed; its grant at the vendor: %s; purged for its owner's write of %s",
        lapsed.facts.connection_id,
        slot.connector_id,
        "skipped" if outcome is None else outcome.outcome,
        claimant,
    )


async def let_go(connection: StoredConnection, means: LettingGo | None = None) -> oauth_client.RevokeOutcome | None:
    """Let go of the credential ``connection`` holds, by ``means`` or by its connector as it stands.

    ``None`` where there is nothing to let go of: a connection already ``revoked``, or one of a
    kind other than ``oauth`` whose connector has no ``revoke`` step. Secrets that cannot be opened,
    and a step that raises, answer ``failed``, their cause logged.
    """
    facts = connection.facts
    if facts.state == "revoked":
        return None
    if means is None:
        means = letting_go_of(facts.connector_id)
    if means.revoke is None and facts.kind != "oauth":
        return None
    try:
        record = open_record(connection)
    except crypto.ConnectorEncryptionConfigError:
        raise
    except Exception:
        # Logged where it was opened. What was never opened cannot be let go of.
        return oauth_client.RevokeOutcome(outcome="failed")
    if means.revoke is None:
        return await revoke_grant(record, means)
    try:
        answer = await means.revoke(record)
    except Exception:
        logger.warning(
            "connectors: the revoke step of connector %s failed on connection %s",
            facts.connector_id,
            facts.connection_id,
            exc_info=True,
        )
        return oauth_client.RevokeOutcome(outcome="failed")
    return oauth_client.RevokeOutcome(outcome="skipped" if answer == "skipped" else "success")


async def revoke_grant(record: ConnectionRecord, means: LettingGo | None = None) -> oauth_client.RevokeOutcome:
    """Best-effort revoke at the vendor of the grant ``record`` holds; a refusal raises nothing, so the act goes on.

    The token revoked is the refresh token when the record has one, else the access token, sent to
    the revocation endpoint of the authorization server the grant is bound to with the grant's
    client. When the grant no longer belongs to what the sign-in names, or its authorization or
    client cannot be resolved, nothing is sent and the outcome is ``failed``; a connector that does
    not stand, or no revocation endpoint, is ``skipped``.
    """
    connection_id = record.connection_id
    token_secret = record.refresh_token or record.access_token
    if token_secret is None:
        raise ValueError(f"connection {connection_id} holds no grant to revoke")
    if means is None:
        means = letting_go_of(record.connector_id)
    descriptor = means.descriptor
    if descriptor is None:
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
            await authorization.resolve_client(
                descriptor, target.resolved, client_id=target.client_id, stored=means.clients
            )
            if target.resolved.guarded
            else None
        )
    except (
        authorization.GrantUnservableError,
        OAuthDiscoveryError,
        ConnectorClientRequiredError,
        crypto.ConnectorBlobUnreadableError,
    ) as exc:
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
