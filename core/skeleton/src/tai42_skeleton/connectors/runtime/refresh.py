"""Serving one connection's record at the moment of use, its OAuth token refreshed under the lock.

:func:`serve_record` answers the record of a connection the resolver chose, its access token
fresh — refreshing proactively before expiry, or reactively (via :func:`force_refresh`) after an
upstream 401. A connection in a refusing state raises the typed error of that state.

Cross-replica safety comes from the per-connection Redis lock plus a
compare-and-set write-back: the hot path reads the record and serves a
still-fresh token without locking; any read-modify-write of the record happens
under :func:`connection_lock`, so N replicas racing a just-expired token
serialise into one upstream refresh. A refresh can outlive the lock's TTL (the
transient-retry budget), so the write-back is keyed on the ciphertext the refresh
began with via ``store.put(expected_blob=...)``: if a peer rotated the stored
record meanwhile, our compare-and-set loses and we serve the peer's record rather
than clobber it. The store decides the race atomically — there is no
re-read-then-write window.

Failure modes map to typed exceptions, each naming the state the connection is left in:

- :class:`ConnectorErroredError` — ``error``: the vendor refused the grant or the client itself
  (``invalid_grant``, a dynamic client's ``invalid_client``), the credential has no refresh token,
  the connector offers no sign-in to renew it under, or no client the vendor still serves can
  refresh it.
- :class:`ConnectorRefreshFailingError` — ``expired``: the bounded retry budget on transient
  errors was exhausted; the next use tries again after the cooldown.
- :class:`ConnectorReconnectRequiredError` — ``revoked``: a record in ``revoked``.
- :class:`ConnectorConnectionError` — the connection is missing (base class).
- :class:`ConnectorInsufficientScopeError` — the server's scope challenge; the owner must reconnect.

Each error of a refusing state carries the record's ``state_text``, which a refresh writes with its cause.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Final

import anyio
from pydantic import SecretStr
from tai42_contract.connectors.errors import ConnectorClientRequiredError, ConnectorError
from tai42_contract.connectors.models import ConnectionRecord, ConnectionState
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.errors import ErrorKind
from tai42_contract.retry import FailureState

from tai42_skeleton.connectors.oauth import authorization, discovery
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError
from tai42_skeleton.connectors.providers.registry import get_connector, not_installed_message
from tai42_skeleton.connectors.runtime import refresh_owner
from tai42_skeleton.connectors.runtime.locks import (
    clear_refresh_cooldown,
    connection_lock,
    open_refresh_cooldown,
    refresh_cooldown_active,
)
from tai42_skeleton.connectors.session_ttl import session_ttl
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.persistence import (
    ConnectionNotFoundError,
    load_as_stored,
    sealed_connection,
    session_end,
)
from tai42_skeleton.connectors.store.redis_pg import token_store

logger = logging.getLogger(__name__)

SAFETY_MARGIN_SECONDS = 60
TRANSIENT_RETRY_BUDGET = 5
TRANSIENT_BACKOFF_BASE_SECONDS = 1.0
TRANSIENT_BACKOFF_FACTOR = 2.0


class _Retry:
    """A transient refresh failure inside the budget: back off and try again."""


_RETRY: Final = _Retry()


# -- Errors -----------------------------------------------------------------


_AUTH_EXPIRED_TEXTS: Final[dict[FailureState, str]] = {
    FailureState.NEVER_REACHED: (
        "the sign-in had expired before the call was run; it has been renewed; this call was not made"
    ),
    FailureState.NOT_KNOWN: (
        "the sign-in expired during the call; it has been renewed; "
        "this call was not sent again because the tool may have acted"
    ),
    FailureState.RAN: "the tool answered that the sign-in had expired; it has been renewed; this call was not repeated",
}


class ConnectorAuthExpiredError(ConnectorError):
    """Raised by the mcp adapter when a call's access token had expired: the token is renewed, the call has no answer.

    The message says what is known of the call, ``state``. Carries the connection identity the user
    needs to reconnect so callers can branch without parsing the message.
    """

    def __init__(
        self,
        *,
        connection_id: str,
        connector_id: str,
        sub_service: str | None,
        state: FailureState,
    ) -> None:
        """Store the connection identity and take the message of ``state``."""
        super().__init__(_AUTH_EXPIRED_TEXTS[state])
        self.connection_id = connection_id
        self.connector_id = connector_id
        self.sub_service = sub_service


class ConnectorInsufficientScopeError(ConnectorError):
    """The server answered a managed call with a scope challenge: the token lacks ``scopes``.

    A refresh cannot widen a grant, so only the user's reconnect can give the token the scopes;
    ``scopes`` are the challenge's, in its order (possibly none).
    """

    # Only the user's reconnect resolves it, so it is never a retryable kind.
    __tai_error_kind__ = ErrorKind.UNAUTHORIZED

    def __init__(
        self,
        *,
        connection_id: str,
        connector_id: str,
        sub_service: str | None,
        scopes: list[str],
    ) -> None:
        """Store the connection identity and the scopes the server named, and format the message."""
        named = " ".join(scopes) if scopes else "none named"
        super().__init__(
            f"the server of connection_id={connection_id} connector_id={connector_id} sub_service={sub_service} "
            f"refused the token for lacking scopes ({named}); reconnect the account to grant them"
        )
        self.connection_id = connection_id
        self.connector_id = connector_id
        self.sub_service = sub_service
        self.scopes = list(scopes)


class ConnectorConnectionError(ConnectorError):
    """A managed connection is missing or unusable — base class for the typed connector errors."""

    def __init__(self, message: str, *, connection_id: str | None):
        """Store the failing ``connection_id`` (``None``: an entry refused before any connection) for callers."""
        super().__init__(message)
        self.connection_id = connection_id


class ConnectorStateRefusedError(ConnectorConnectionError):
    """A connection in a state the resolver refuses: ``state`` names it, ``state_text`` is its writer's sentence."""

    state: ConnectionState

    def __init__(self, message: str, *, connection_id: str | None, state_text: str | None = None):
        """Store the refused connection's ``state_text`` beside its id."""
        super().__init__(message, connection_id=connection_id)
        self.state_text = state_text


class ConnectorReconnectRequiredError(ConnectorStateRefusedError):
    """The connection is ``revoked`` — the owner must reconnect."""

    state: ConnectionState = "revoked"


class ConnectorRefreshFailingError(ConnectorStateRefusedError):
    """The token expired and its refresh failed; a later use tries again."""

    state: ConnectionState = "expired"


class ConnectorErroredError(ConnectorStateRefusedError):
    """The connection is in ``error``: its refresh was refused for good — the owner must reconnect."""

    state: ConnectionState = "error"


# -- Helpers --------------------------------------------------------------


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _seconds_until_expiry(record: ConnectionRecord) -> float | None:
    expires_at = record.access_token_expires_at
    if expires_at is None:
        return None
    return (expires_at - _now_utc()).total_seconds()


def _is_fresh(record: ConnectionRecord) -> bool:
    """Whether a ``connected`` record's credential may be served without a refresh.

    No expiry: valid until the server says otherwise. With a refresh token, the safety margin keeps
    a refresh ahead of the expiry; with none, nothing can renew it, so it is served to the expiry.
    """
    if record.state != "connected":
        return False
    remaining = _seconds_until_expiry(record)
    if remaining is None:
        return True
    margin = SAFETY_MARGIN_SECONDS if record.refresh_token is not None else 0
    return remaining > margin


async def _persist(record: ConnectionRecord, *, expected_blob: bytes) -> bool:
    """Encrypt and compare-and-set the record against the ciphertext the refresh began with.

    Returns ``True`` if the durable write committed, ``False`` on a CAS miss — a peer
    rotated the stored record while our refresh was in flight, so our result is stale
    and must not overwrite theirs.
    """
    return await token_store().put(sealed_connection(record), expected_blob=expected_blob)


async def _load(connection_id: str, *, durable: bool = False) -> tuple[ConnectionRecord, StoredConnection]:
    """Load the record together with the stored connection it was opened from.

    The stored ciphertext is the CAS handle for a later write-back. ``durable`` is the store's: what is
    decided under the connection lock is decided on the durable record.
    """
    try:
        return await load_as_stored(connection_id, durable=durable)
    except ConnectionNotFoundError as exc:
        raise ConnectorConnectionError(
            f"connection {connection_id} not found",
            connection_id=connection_id,
        ) from exc


# -- Keep-alive ------------------------------------------------------------


async def _keep_alive(record: ConnectionRecord, stored: StoredConnection) -> None:
    """Move the session end of a record served without a write to a life from this use.

    The store ends a connection at the end it holds and moves it only when written, so every use
    writes it: the SAME sealed blob back through the compare-and-set (never a re-encryption: the
    stored ciphertext stays byte for byte, so every other writer's compare-and-set still matches).
    A ``False`` put means the stored blob was changed or is gone meanwhile, and leaves the row as that
    writer left it; a store error is logged at WARNING and the credential is still served.
    """
    moved = session_end(session_ttl(record.connector_id))
    try:
        await token_store().put(replace(stored, session_expires_at=moved), expected_blob=stored.blob)
    except Exception:
        logger.warning(
            "connectors: keep-alive write of %s failed; serving the credential",
            record.connection_id,
            exc_info=True,
        )


# -- Refresh (under the connection lock) ----------------------------------


async def _serve_rotated_peer(connection_id: str) -> ConnectionRecord:
    """Resolve the credential to serve after our write-back lost the compare-and-set.

    A peer rotated the stored record while our refresh was in flight (the connection
    lock's TTL can elapse before a slow refresh finishes its retry budget). Re-read the
    peer's current record once and serve it instead of clobbering it with our stale
    result.
    """
    logger.warning(
        "connectors: refresh write-back lost the compare-and-set for %s — a "
        "concurrent refresh rotated the record; serving the peer's record",
        connection_id,
    )
    peer, _ = await _load(connection_id, durable=True)
    return _serve_peer(peer)


def _serve_peer(peer: ConnectionRecord) -> ConnectionRecord:
    """Resolve the record to serve when our refresh was fenced out by a peer."""
    if peer.state == "connected":
        return peer
    raise refusal_of_state(peer)


def refusal_of_state(record: ConnectionRecord) -> ConnectorStateRefusedError:
    """The typed error of a record in a refusing state (``revoked``, ``error`` or ``expired``)."""
    connection_id, state_text = record.connection_id, record.state_text
    if record.state == "revoked":
        return ConnectorReconnectRequiredError(
            f"connection {connection_id} requires reconnect", connection_id=connection_id, state_text=state_text
        )
    if record.state == "error":
        return ConnectorErroredError(
            f"connection {connection_id} is in error: {state_text}", connection_id=connection_id, state_text=state_text
        )
    return ConnectorRefreshFailingError(
        f"connection {connection_id} is expired: {state_text}", connection_id=connection_id, state_text=state_text
    )


def _observe_section(task: asyncio.Task[Any]) -> None:
    """Log the outcome of a section whose caller was cancelled while it ran."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        return
    if isinstance(exc, ConnectorError):
        logger.warning("connectors: refresh section ended with %s after its caller left: %s", type(exc).__name__, exc)
    else:
        logger.error("connectors: refresh section failed after its caller left", exc_info=exc)


async def _finish_section[T](section: Callable[[], Awaitable[T]]) -> T:
    """Run ``section`` to completion whatever cancels the caller, then let the cancellation through.

    A refresh request and its write-back are one section: cutting it between the token endpoint's
    answer and the write-back loses a rotated refresh token. The section runs as a task awaited
    through ``asyncio.shield``; on a cancellation the caller waits for it inside a shielded anyio
    scope (an anyio cancel scope re-delivers its cancellation at every wake-up, so a plain re-await
    would spin) and then re-raises the cancellation.
    """
    task = asyncio.ensure_future(section())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await asyncio.wait([task])
        _observe_section(task)
        raise


def _descriptor_for(record: ConnectionRecord) -> ConnectorDescriptor:
    try:
        return get_connector(record.connector_id).descriptor
    except KeyError as exc:
        # The item that ships the connector was uninstalled since this connection was created —
        # there is no sign-in to drive the refresh.
        raise ConnectorConnectionError(
            not_installed_message(record.connector_id), connection_id=record.connection_id
        ) from exc


async def _errored(record: ConnectionRecord, started_blob: bytes, cause: str) -> ConnectionRecord:
    """Persist ``error``, its text naming ``cause`` (compare-and-set), and raise; a lost race serves the peer."""
    errored = record.rewritten({"state": "error", "state_text": f"the sign-in could not be renewed: {cause}"})
    if not await _persist(errored, expected_blob=started_blob):
        return await _serve_rotated_peer(record.connection_id)
    raise refusal_of_state(errored)


async def _transient_failure(
    record: ConnectionRecord, started_blob: bytes, attempt: int, cause: Exception
) -> ConnectionRecord | _Retry:
    """Count a transient failure; past the budget, persist ``expired``, arm the cooldown and raise."""
    connection_id = record.connection_id
    if attempt < TRANSIENT_RETRY_BUDGET:
        return _RETRY
    expired = record.rewritten({"state": "expired", "state_text": f"the sign-in could not be renewed now: {cause}"})
    if not await _persist(expired, expected_blob=started_blob):
        return await _serve_rotated_peer(connection_id)
    # Arm the circuit breaker so the next tool calls fail fast for the
    # cooldown window instead of each re-burning the full retry budget.
    await open_refresh_cooldown(connection_id)
    logger.warning(
        "connectors: refresh transient budget exhausted for %s",
        connection_id,
    )
    raise refusal_of_state(expired) from cause


async def _retire_refused_client(descriptor: ConnectorDescriptor, client: authorization.ResolvedClient) -> None:
    """A dynamic client its authorization server refused: mark its row dead and drop the cached documents.

    The next login then registers a new client at the endpoint discovery finds afresh. Only a
    dynamic client's refusal is terminal (the vendor app's ``invalid_client`` is a failing
    refresh), so only a dynamic client reaches here.
    """
    if client.source != "dynamic" or client.client_row_id is None:
        raise RuntimeError(f"a {client.source} client's invalid_client is not terminal")
    await client_store.active_client_store().mark_dead(client.client_row_id)
    discovery.forget(descriptor.discovery_url)
    logger.warning("connectors: the authorization server refused the dynamic client of connector %s", descriptor.id)


async def _attempt(
    *,
    record: ConnectionRecord,
    started_blob: bytes,
    descriptor: ConnectorDescriptor,
    target: authorization.GrantAuthorization,
    client: authorization.ResolvedClient,
    refresh_token: str,
    attempt: int,
) -> ConnectionRecord | _Retry:
    """One refresh request and the write-back of its result: the section that must finish."""
    connection_id = record.connection_id
    try:
        token_resp = await oauth_client.refresh(
            descriptor=descriptor,
            resolved=target.resolved,
            client=client,
            refresh_token=refresh_token,
            resource=target.resource,
        )
    except oauth_client.TokenRefreshFailedError as exc:
        if exc.reason == "invalid_client":
            await _retire_refused_client(descriptor, client)
        if exc.reason in ("invalid_grant", "invalid_client"):
            # The invalid_grant may be spurious: a peer rotated our refresh_token
            # out from under us. Compare-and-set the terminal state so a lost race
            # never clobbers the peer's healthy record.
            return await _errored(record, started_blob, str(exc))
        return await _transient_failure(record, started_blob, attempt, exc)

    # Success. Write the new access token and any rotated refresh token in
    # the same record. The write is a compare-and-set: if a peer already
    # rotated the record while ours was in flight, serve the peer's record
    # rather than overwrite it with our (now superseded) tokens.
    refreshed = _with_refreshed_tokens(record, token_resp)
    if not await _persist(refreshed, expected_blob=started_blob):
        return await _serve_rotated_peer(connection_id)
    await clear_refresh_cooldown(connection_id)
    return refreshed


async def _refresh(record: ConnectionRecord, started_blob: bytes) -> ConnectionRecord:
    """Drive the upstream OAuth refresh and persist the result.

    Must run under :func:`connection_lock`.

    Always refreshes — both callers have already decided a refresh is needed
    (the freshness gate lives in :func:`serve_record` under the lock;
    :func:`force_refresh` is invoked after an upstream 401 told us the token is
    dead despite the local clock). On transient failures — the token endpoint's or
    discovery's — it retries with exponential backoff up to :data:`TRANSIENT_RETRY_BUDGET`.

    The grant is refreshed the way it was obtained (:func:`authorization.resolve_for_grant`); a
    grant whose connector has no sign-in any more or names another authorization server, a record with
    no refresh token (an ``external`` credential never has one), and a grant with no client to refresh
    it with (no vendor app, a dead or removed stored client) each write ``error`` before anything is
    sent. The client
    is resolved at each attempt, so a vendor app replaced meanwhile is picked up by the next one. Each request and
    its write-back run as one section that finishes even when the caller is cancelled; waiting for
    discovery and the back-off sleep stay cancellable.

    ``started_blob`` is the ciphertext this refresh loaded from. Every write-back
    is a compare-and-set against it: if the stored blob has since rotated, a peer
    refresh won the race, the store rejects our write, and we serve the peer's
    record instead of clobbering it (see :func:`_serve_rotated_peer`).
    """
    connection_id = record.connection_id
    descriptor = _descriptor_for(record)
    if record.refresh_token is None:
        return await _finish_section(lambda: _errored(record, started_blob, "the credential has no refresh token"))
    refresh_token = record.refresh_token.get_secret_value()
    attempt = 0
    while True:
        attempt += 1
        try:
            target = await authorization.resolve_for_grant(descriptor, record.grant)
            client = await authorization.resolve_client(descriptor, target.resolved, client_id=target.client_id)
        except (authorization.GrantUnservableError, ConnectorClientRequiredError) as exc:
            logger.warning("connectors: connection %s cannot be refreshed: %s", connection_id, exc)
            return await _finish_section(lambda exc=exc: _errored(record, started_blob, str(exc)))
        except OAuthDiscoveryError as exc:
            logger.warning("connectors: refresh of %s could not resolve its authorization: %s", connection_id, exc)
            outcome = await _finish_section(lambda exc=exc, n=attempt: _transient_failure(record, started_blob, n, exc))
        else:
            outcome = await _finish_section(
                lambda target=target, client=client, n=attempt: _attempt(
                    record=record,
                    started_blob=started_blob,
                    descriptor=descriptor,
                    target=target,
                    client=client,
                    refresh_token=refresh_token,
                    attempt=n,
                )
            )
        if not isinstance(outcome, _Retry):
            return outcome
        backoff = TRANSIENT_BACKOFF_BASE_SECONDS * (TRANSIENT_BACKOFF_FACTOR ** (attempt - 1))
        logger.info(
            "connectors: refresh transient failure %d/%d for %s (retry in %.1fs)",
            attempt,
            TRANSIENT_RETRY_BUDGET,
            connection_id,
            backoff,
        )
        await asyncio.sleep(backoff)


def _with_refreshed_tokens(record: ConnectionRecord, token_resp: oauth_client.TokenResponse) -> ConnectionRecord:
    """``record``, ``connected`` with the refresh result.

    The refreshed access token and its expiry, any rotated refresh token (rotation-style providers)
    and any newly granted scopes.
    """
    fields: dict[str, Any] = {
        "state": "connected",
        "state_text": None,
        "access_token": SecretStr(token_resp.access_token),
        "access_token_expires_at": token_resp.expires_at,
    }
    if token_resp.refresh_token:
        fields["refresh_token"] = SecretStr(token_resp.refresh_token)
    if token_resp.granted_scopes:
        fields["granted_scopes"] = list(token_resp.granted_scopes)
    return record.rewritten(fields)


# -- Public API -----------------------------------------------------------


async def serve_record(
    connection_id: str,
    *,
    allow_refresh: bool = True,
    loaded: tuple[ConnectionRecord, StoredConnection] | None = None,
) -> ConnectionRecord | None:
    """The record of ``connection_id`` as it is served now, its credential not past its expiry.

    A ``revoked`` or ``error`` record raises its state's error. A ``connected`` record whose
    credential has no expiry or is not due is served without the lock; otherwise (its token due, or
    the record ``expired``) the slow path runs through the refresh owner: under
    :func:`connection_lock` it re-loads the record and refreshes only if still needed. A record
    served without a write to a caller that may refresh is kept alive (:func:`_keep_alive`).

    ``allow_refresh=False`` makes the resolution read-only for an idempotent caller (the
    single-connection reachability probe): serve a record that needs no refresh, else return
    ``None``. It never takes the lock, drives an upstream refresh, persists anything, or opens the
    refresh cooldown breaker — a read must not mutate the connection.

    ``loaded`` is the record and the stored connection the caller already read of ``connection_id``; it is served
    in place of a first read, so a use reads the store once.
    """
    while True:
        record, stored = loaded if loaded is not None else await _load(connection_id)
        loaded = None
        if record.state in ("revoked", "error"):
            if not allow_refresh:
                return None
            raise refusal_of_state(record)
        if _is_fresh(record):
            if allow_refresh:
                await _keep_alive(record, stored)
            return record
        if not allow_refresh:
            return None

        result = await refresh_owner.run(connection_id, lambda record=record: _refresh_if_due(record))
        if not isinstance(result, refresh_owner.ResolveAgain):
            return result


async def _cooling_down(record: ConnectionRecord) -> bool:
    """Whether ``record`` is ``expired`` and its last failing refresh is too recent to try another.

    A record connected anew since that refresh is not held back by it.
    """
    return record.state == "expired" and await refresh_cooldown_active(record.connection_id)


async def _refresh_if_due(record: ConnectionRecord) -> ConnectionRecord:
    """The slow path of a use that read ``record``: refresh under the connection lock, if still due.

    Fast-fail on a live refresh-cooldown breaker before even queueing on the lock (so a
    failing connection cannot re-burn the full retry budget on every call and stampede
    the lock-timeout waiters behind it), then under the lock re-load and re-check
    freshness/cooldown/state before driving :func:`_refresh`.
    """
    if await _cooling_down(record):
        raise refusal_of_state(record)

    connection_id = record.connection_id
    async with connection_lock(connection_id):
        current, stored = await _load(connection_id, durable=True)
        if current.state in ("revoked", "error"):
            raise refusal_of_state(current)
        if _is_fresh(current):
            return current
        # A peer may have opened the breaker while we waited for the lock.
        if await _cooling_down(current):
            raise refusal_of_state(current)
        return await _refresh(current, stored.blob)


async def force_refresh(
    connection_id: str,
    *,
    failed_access_token: str | None = None,
) -> ConnectionRecord:
    """Drive an upstream refresh of a refused access token once and return the fresh credential.

    Called by the MCP tool-call adapter when a managed server calls the token of a call
    expired — the cached token raced a cross-replica rotation and what is sent next needs a
    guaranteed-fresh token. Runs
    through the refresh owner; a caller that joined a refresh in flight for the
    connection comes through here once more and its fence sees the replaced token.

    Fences on the failing token: ``failed_access_token`` is the access token the
    401'd call used. Under the lock the record is re-loaded; if a peer already
    rotated the stored token (it no longer equals the failing one), the peer's
    refresh already fixed it — serve the peer's record instead of driving another
    upstream refresh. Refreshing again would, on a single-active-token /
    rotation-invalidating provider, kill the healthy token a peer just minted and
    turn N concurrent 401s into a spurious ``ConnectorAuthExpiredError``.

    A connection already in refresh cooldown fails fast without an upstream call.
    """
    while True:
        result = await refresh_owner.run(connection_id, lambda: _force_refresh_slow(connection_id, failed_access_token))
        if not isinstance(result, refresh_owner.ResolveAgain):
            return result


async def _force_refresh_slow(connection_id: str, failed_access_token: str | None) -> ConnectionRecord:
    async with connection_lock(connection_id):
        record, stored = await _load(connection_id, durable=True)
        # A ``revoked`` or ``error`` record cannot be revived by another exchange; fail fast
        # before the token fence or cooldown so a known-dead token is never burned and the
        # terminal state is not re-persisted.
        if record.state in ("revoked", "error"):
            raise refusal_of_state(record)
        held = None if record.access_token is None else record.access_token.get_secret_value()
        if failed_access_token is not None and held != failed_access_token:
            # A peer rotated the token while we waited for the lock; serve
            # (or raise on) its record rather than refreshing again.
            return _serve_peer(record)
        if held is None:
            raise RuntimeError(f"force_refresh called on connection {connection_id}, which holds no token to refresh")
        if await _cooling_down(record):
            raise refusal_of_state(record)
        return await _refresh(record, stored.blob)


SCOPES_WANTED_MAX = 50


async def note_scopes_wanted(connection_id: str, scopes: list[str]) -> bool:
    """Add ``scopes`` to the record's ``scopes_wanted`` (the union, in order, without duplicates).

    The next reconnect asks for them. Returns whether a write committed: a connection that is no
    ``oauth`` one (its reconnect asks for no scope), nothing new, a union past
    :data:`SCOPES_WANTED_MAX` (logged at WARNING) and a compare-and-set lost twice (logged at WARNING;
    the next scope challenge notes them again) write nothing. The state is not touched. A store
    error propagates.
    """
    async with connection_lock(connection_id):
        for attempt in (1, 2):
            record, stored = await _load(connection_id, durable=True)
            if record.kind != "oauth":
                return False
            union = list(dict.fromkeys([*record.scopes_wanted, *scopes]))
            if union == record.scopes_wanted:
                return False
            if len(union) > SCOPES_WANTED_MAX:
                logger.warning(
                    "connectors: connection %s would want %d scopes (more than %d); "
                    "the challenge's scopes are not noted",
                    connection_id,
                    len(union),
                    SCOPES_WANTED_MAX,
                )
                return False
            record.scopes_wanted = union
            if await _persist(record, expected_blob=stored.blob):
                return True
            if attempt == 1:
                logger.info(
                    "connectors: noting wanted scopes of %s lost the compare-and-set; retrying once", connection_id
                )
    logger.warning(
        "connectors: noting wanted scopes of %s lost the compare-and-set twice; not noted this time", connection_id
    )
    return False
