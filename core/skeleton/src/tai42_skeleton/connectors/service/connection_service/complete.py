"""Finish a connection from the OAuth callback.

Exchange the code, persist the record (fresh connect), or replace the grant on an existing record
(reconnect / toggle-on) — a reconnect that names the ``oauth`` way re-makes a ``form`` connection
under it, its id, owner and visibility kept. The write is the owner's: a fresh connect's under its
owner's standing, a reconnect's or toggle's under the record's lock and its owner's standing, so a
principal's end and the callback never both write one connection. The exchange runs before the
write and the revocation of a fresh grant no record holds after it, neither under a lock.
"""

from __future__ import annotations

import base64
import json
import logging
import uuid
from datetime import UTC, datetime

from pydantic import SecretStr
from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionGrant, ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.connectors.service import CompleteConnectResult, ConnectionConflictError
from tai42_contract.ownership import OwnershipAct

from tai42_skeleton.connectors.oauth import authorization, state
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.discovery import same_issuer
from tai42_skeleton.connectors.providers.registry import not_installed_message
from tai42_skeleton.connectors.service import connection_service as _svc
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.ownership import owned_writes, owners_write

from .connect_ask import complete_connect_ask
from .listing import list_the_acts_entries
from .ownership import CONNECTION_FEATURE
from .persist import _persist, slot_of

logger = logging.getLogger(__name__)


async def complete_connect(
    *,
    flow_id: str,
    code: str | None,
    iss: str | None = None,
    error: str | None = None,
) -> CompleteConnectResult:
    """Finish a login from its redirect: check the issuer, exchange the code, persist the record.

    The flow record is single-use and is consumed first. Before ``error`` or ``code`` is acted on,
    the redirect's ``iss`` is checked against the issuer the login was started with (a mismatch
    raises :class:`~tai42_skeleton.connectors.oauth.authorization.OAuthIssuerMismatchError`); an
    accepted ``error`` raises ``OAuthAuthorizationCancelledError``. The token-exchange
    ``redirect_uri`` is the one stored at authorize-start (byte-identical per RFC 6749), and the
    login's recorded issuer, resource and client are the truth for this exchange: when the
    connector's authorization now resolves to another issuer or resource the completion fails
    before any token request. Once the record is persisted, the entries of the sub-services it
    enables are listed with it (:func:`list_the_acts_entries`), and the connect ask the flow names
    is completed with it (:func:`complete_connect_ask`), its outcome on the result.
    """
    flow_state = await state.get_and_delete(flow_id)
    if flow_state is None:
        raise oauth_client.OAuthError("state mismatch: no flow record found for the given flow_id")

    authorization.check_redirect_issuer(
        recorded_issuer=flow_state.issuer, iss_required=flow_state.iss_required, iss=iss
    )
    if error is not None:
        # The provider's error text is neither acted on nor echoed: only its presence.
        raise authorization.OAuthAuthorizationCancelledError("the authorization server reported an error")
    if not code:
        raise oauth_client.OAuthError("the authorization response carries no code")

    try:
        entry = _svc.get_connector(flow_state.connector_id)
    except KeyError as exc:
        # The item that ships the connector was uninstalled between authorize-start and
        # completion; surface it as a typed OAuthError so the router maps it to a 4xx failed
        # body instead of a raw 500.
        raise oauth_client.OAuthError(not_installed_message(flow_state.connector_id)) from exc
    descriptor = entry.connector

    # Defence in depth: re-validate the stored redirect_uri against the allow-list
    # at the token exchange, not only at authorize-start, so a redirect_uri that
    # fell off the allow-list since authorize-start cannot drive an exchange.
    oauth_client.validate_redirect_uri(flow_state.redirect_uri)

    resolved = await authorization.resolve_authorization(descriptor, bound_issuer=flow_state.issuer)
    if not same_issuer(flow_state.issuer, resolved.issuer):
        raise oauth_client.OAuthError(
            f"connector {descriptor.id!r} now resolves to issuer {resolved.issuer!r}; "
            f"the login was started with {flow_state.issuer!r}"
        )
    if resolved.resource != flow_state.resource:
        raise oauth_client.OAuthError(
            f"connector {descriptor.id!r} now resolves to resource {resolved.resource!r}; "
            f"the login was started for {flow_state.resource!r}"
        )
    client = await authorization.resolve_client(
        descriptor, resolved, redirect_uri=flow_state.redirect_uri, client_id=flow_state.client_id
    )

    # A declared sign-in's first Connect must return a refresh token. A
    # discovered sign-in's server may issue none; on RECONNECT / TOGGLE an
    # existing one may be inherited in _complete_reconnect_or_toggle.
    require_refresh_token = flow_state.operation == state.FlowOperation.CONNECT and not descriptor.is_discovered
    token_resp = await _exchange(
        descriptor=descriptor,
        resolved=resolved,
        client=client,
        code=code,
        flow_state=flow_state,
        require_refresh_token=require_refresh_token,
    )
    grant = authorization.grant_for(resolved, client)

    regrant = flow_state.operation in (state.FlowOperation.RECONNECT, state.FlowOperation.TOGGLE_SUBSERVICE_ON)
    complete_write = _complete_reconnect_or_toggle if regrant else _complete_fresh_connect
    record = await complete_write(
        flow_state=flow_state,
        item=entry.item,
        descriptor=descriptor,
        resolved=resolved,
        client=client,
        token_resp=token_resp,
        grant=grant,
    )
    return CompleteConnectResult(
        connection_id=record.connection_id,
        return_url=flow_state.return_url,
        operation=flow_state.operation,
        ask_outcome=await complete_connect_ask(record, flow_state.ask),
    )


async def _complete_fresh_connect(
    *,
    flow_state: state.OAuthFlowState,
    item: str,
    descriptor: ConnectorDescriptor,
    resolved: authorization.ResolvedAuthorization,
    client: authorization.ResolvedClient,
    token_resp: oauth_client.TokenResponse,
    grant: ConnectionGrant,
) -> ConnectionRecord:
    """Write the new record the sign-in made, its owner's create, and list its entries with it.

    A write that fails revokes the answer's fresh grant (:func:`_revoke_fresh_grant`), no record holding it.
    """
    account_identity = _extract_account_identity(token_resp.raw) or "unknown"

    connection_id = str(uuid.uuid4())
    record = ConnectionRecord(
        owner=flow_state.owner,
        connection_id=connection_id,
        connector_id=flow_state.connector_id,
        way=flow_state.way,
        kind="oauth",
        account_identity=account_identity,
        enabled_sub_services=list(flow_state.enabled_sub_services),
        granted_scopes=token_resp.granted_scopes or list(flow_state.requested_scopes),
        access_token=SecretStr(token_resp.access_token),
        refresh_token=SecretStr(token_resp.refresh_token) if token_resp.refresh_token is not None else None,
        access_token_expires_at=token_resp.expires_at,
        grant=grant,
        created_at=datetime.now(UTC),
    )

    # create_only guards against a duplicate connection_id (fresh UUID, so a collision is a hard
    # error rather than a silent overwrite); the connector's held slot raises its 409 here, and an
    # owner that ended since the start its refusal.
    try:
        async with owned_writes(CONNECTION_KIND, (flow_state.owner,)):
            await _persist(record, create_only=True)
    except Exception:
        # The just-issued grant is brand-new and unshared; the completion failed before it was
        # persisted, so revoke it upstream rather than orphan a live consent. Best-effort, never
        # masks the original error.
        await _revoke_fresh_grant(descriptor, resolved, client, token_resp)
        raise
    await list_the_acts_entries(record, item)
    return record


async def _exchange(
    *,
    descriptor: ConnectorDescriptor,
    resolved: authorization.ResolvedAuthorization,
    client: authorization.ResolvedClient,
    code: str,
    flow_state: state.OAuthFlowState,
    require_refresh_token: bool,
) -> oauth_client.TokenResponse:
    """Exchange the login's code; a dynamic client the server answers ``invalid_client`` is marked dead first.

    The registration is gone, so the user's next attempt registers a new client. A manual client
    is never marked: an administrator corrects it.
    """
    try:
        return await oauth_client.exchange_code(
            descriptor=descriptor,
            resolved=resolved,
            client=client,
            code=code,
            code_verifier=flow_state.pkce_verifier,
            redirect_uri=flow_state.redirect_uri,
            resource=flow_state.resource,
            require_refresh_token=require_refresh_token,
        )
    except oauth_client.CodeExchangeFailedError as exc:
        if exc.error_code == "invalid_client" and client.source == "dynamic" and client.client_row_id is not None:
            await client_store.active_client_store().mark_dead(client.client_row_id)
            logger.warning(
                "connectors: the authorization server refused the dynamic client of connector %s; marked it dead",
                descriptor.id,
            )
        raise


async def _revoke_fresh_grant(
    descriptor: ConnectorDescriptor,
    resolved: authorization.ResolvedAuthorization,
    client: authorization.ResolvedClient,
    token_resp: oauth_client.TokenResponse,
) -> None:
    """Best-effort upstream revoke of a brand-new grant no record holds, its write failed after the code exchange.

    Revokes at the login's own authorization server with the login's own client (there is no stored
    record to read): the refresh token when the answer carried one, else the access token. Called
    where the answer's tokens are the grant's alone: a fresh Connect's failed write, and a reconnect's
    or toggle's write refused for its slot — a record holding no slot is a replaced one, whose tokens
    are gone, so it has none to inherit. Logged, never raises, never masks the caller's original error.
    """
    token = token_resp.refresh_token or token_resp.access_token
    try:
        outcome = await oauth_client.revoke(descriptor=descriptor, resolved=resolved, client=client, token=token)
        logger.warning(
            "connectors: revoked orphaned fresh grant for connector %s (outcome=%s)",
            descriptor.id,
            outcome.outcome,
        )
    except Exception:
        logger.warning(
            "connectors: best-effort revoke of orphaned fresh grant for connector %s raised",
            descriptor.id,
            exc_info=True,
        )


async def _complete_reconnect_or_toggle(
    *,
    flow_state: state.OAuthFlowState,
    item: str,
    descriptor: ConnectorDescriptor,
    resolved: authorization.ResolvedAuthorization,
    client: authorization.ResolvedClient,
    token_resp: oauth_client.TokenResponse,
    grant: ConnectionGrant,
) -> ConnectionRecord:
    """Replace the grant, tokens, scopes and enabled sub-services on an existing record, its owner's edit.

    The record is read, the edit asked of the one ownership check and its owner's standing read
    under the record's lock, then written under the connection lock; an owner that ended, or a
    record passed to another owner, since the start raises their refusal, nothing written.
    A ``form`` record the reconnect re-makes under the ``oauth`` way takes the way, the kind and the
    grant, its values gone. On an ``oauth`` record the old refresh token is kept, when the answer
    carries none, only if the new grant has the record's issuer and client. The record is
    ``connected`` again and ``scopes_wanted`` cleared. A write refused for the connector's slot
    revokes the answer's fresh grant (:func:`_revoke_fresh_grant`) once the locks are released.

    Once the record is persisted, the entries of the sub-services it enables are listed with it
    (:func:`list_the_acts_entries`).
    """
    cid = flow_state.reconnect_connection_id
    if not cid:
        raise oauth_client.OAuthError(f"flow operation {flow_state.operation} requires reconnect_connection_id")

    try:
        async with (
            owners_write(
                CONNECTION_KIND, cid, OwnershipAct.EDIT, feature=CONNECTION_FEATURE, read=lambda: _svc.load_record(cid)
            ),
            _svc.connection_lock(cid),
        ):
            record, started_blob = await _svc.load_record_with_blob(cid)
            refresh_token: SecretStr | None
            if token_resp.refresh_token:
                refresh_token = SecretStr(token_resp.refresh_token)
            elif record.kind == "oauth" and _same_grant(record.grant, grant):
                refresh_token = record.refresh_token
            else:
                refresh_token = None
            expires_at = token_resp.expires_at
            if expires_at is None and refresh_token is not None:
                # An inherited refresh token makes an answer without ``expires_in`` assume the default life.
                expires_at = oauth_client.expiry_without_expires_in(has_refresh_token=True, guarded=resolved.guarded)
            new_enabled = sorted(set(flow_state.enabled_sub_services))
            updated = record.rewritten(
                {
                    "way": flow_state.way,
                    "kind": "oauth",
                    "config_values": {},
                    "account_identity": record.account_identity
                    or _extract_account_identity(token_resp.raw)
                    or "unknown",
                    "access_token": SecretStr(token_resp.access_token),
                    "refresh_token": refresh_token,
                    "access_token_expires_at": expires_at,
                    "grant": grant,
                    "scopes_wanted": [],
                    # A provider that omits ``scope`` on the exchange is treated as granting exactly what
                    # this flow requested (mirrors the CONNECT path), never as revoking every scope.
                    "granted_scopes": list(token_resp.granted_scopes or flow_state.requested_scopes),
                    "state": "connected",
                    "state_text": None,
                    "enabled_sub_services": new_enabled,
                }
            )
            # Compare-and-set against the ciphertext this operation loaded: the lock is best-effort, so
            # a peer (e.g. a token refresh that rotated the refresh token) may have written meanwhile —
            # losing the CAS raises rather than clobbering the peer's record. The write claims the
            # connector's slot: a replaced record beside its owner's live private one meets the private
            # 409, and a lapsed one holding the slot is purged by the claim.
            await _persist(updated, expected_blob=started_blob, slot=slot_of(updated))

            # Recovery: an explicit reconnect restores fresh tokens, so drop any refresh-cooldown
            # breaker a prior failing run armed — otherwise a fresh token already inside the safety
            # margin would be fast-failed by the still-live cooldown until it expires.
            await _svc.clear_refresh_cooldown(cid)
    except ConnectionConflictError:
        await _revoke_fresh_grant(descriptor, resolved, client, token_resp)
        raise

    await list_the_acts_entries(updated, item)
    return updated


def _same_grant(old: ConnectionGrant | None, new: ConnectionGrant | None) -> bool:
    """Whether two grants come from the same authorization server and client (two ``None`` grants are equal)."""
    if old is None or new is None:
        return old is None and new is None
    return same_issuer(old.issuer, new.issuer) and old.client_id == new.client_id


def _extract_account_identity(raw_token_payload: dict) -> str | None:
    """Recover the connected account's email from an id_token (best-effort).

    The id_token is decoded WITHOUT signature verification — it was just returned
    over the TLS channel we initiated, so its origin is trusted enough for
    display only. Auth decisions rely on the access token.
    """
    id_token = raw_token_payload.get("id_token")
    if not id_token:
        return None
    try:
        parts = id_token.split(".")
        if len(parts) != 3:
            return None
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        return payload.get("email")
    except Exception:
        logger.warning(
            "connectors: id_token parse for account identity failed",
            exc_info=True,
        )
        return None
