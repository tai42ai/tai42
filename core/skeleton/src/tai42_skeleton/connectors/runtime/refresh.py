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
  (``invalid_grant``, a dynamic client's ``invalid_client``), the grant has no refresh token, or no
  client the vendor still serves can refresh it; the cause is the record's ``state_error``.
- :class:`ConnectorRefreshFailingError` — ``expired``: the bounded retry budget on transient
  errors was exhausted; the next use tries again after the cooldown.
- :class:`ConnectorReconnectRequiredError` — ``revoked``: a record in ``revoked``.
- :class:`ConnectorConnectionError` — the connection is missing (base class).
- :class:`ConnectorInsufficientScopeError` — the server's scope challenge; the owner must reconnect.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import anyio
from pydantic import SecretStr
from tai42_contract.connectors.errors import ConnectorClientRequiredError, ConnectorError
from tai42_contract.connectors.models import ConnectionRecord, ConnectionState
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.errors import ErrorKind

from tai42_skeleton.connectors.oauth import authorization, crypto, discovery
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError
from tai42_skeleton.connectors.providers.registry import get_connector, not_installed_message
from tai42_skeleton.connectors.runtime import refresh_owner
from tai42_skeleton.connectors.runtime.locks import (
    claim_keep_alive,
    clear_refresh_cooldown,
    connection_lock,
    open_refresh_cooldown,
    refresh_cooldown_active,
)
from tai42_skeleton.connectors.settings import connector_engine_config
from tai42_skeleton.connectors.store import client_store, token_store
from tai42_skeleton.connectors.store.persistence import (
    ConnectionNotFoundError,
    load_record_with_blob,
    session_expires_at_for,
)

logger = logging.getLogger(__name__)

SAFETY_MARGIN_SECONDS = 60
TRANSIENT_RETRY_BUDGET = 5
TRANSIENT_BACKOFF_BASE_SECONDS = 1.0
TRANSIENT_BACKOFF_FACTOR = 2.0


class _Retry:
    """A transient refresh failure inside the budget: back off and try again."""


_RETRY: Final = _Retry()


# -- Errors -----------------------------------------------------------------


class ConnectorAuthExpiredError(ConnectorError):
    """Raised by the mcp adapter when ``token_expired`` persists after a force-refresh + retry.

    Carries the connection identity the user needs to reconnect so callers can branch
    without parsing the message.
    """

    def __init__(
        self,
        *,
        connection_id: str,
        connector_id: str,
        sub_service: str | None,
    ) -> None:
        """Store the connection identity the user must reconnect and format the message."""
        super().__init__(
            f"token_expired persisted after force-refresh for "
            f"connection_id={connection_id} "
            f"connector_id={connector_id} sub_service={sub_service}"
        )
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
    """A connection in a state the resolver refuses; ``state`` names it."""

    state: ConnectionState


class ConnectorReconnectRequiredError(ConnectorStateRefusedError):
    """The connection is ``revoked`` — the owner must reconnect."""

    state: ConnectionState = "revoked"


class ConnectorRefreshFailingError(ConnectorStateRefusedError):
    """The token expired and its refresh failed within the transient-retry budget."""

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
    """Whether a ``connected`` record's access token may be served without a refresh.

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


def _served(record: ConnectionRecord) -> ConnectionRecord:
    if record.access_token is None:
        # An oauth record without a token is corrupt — fail loudly, never serve
        # an unauthenticated credential as if it were authenticated.
        raise ConnectorConnectionError(
            f"oauth record {record.connection_id} has no access_token",
            connection_id=record.connection_id,
        )
    return record


async def _persist(record: ConnectionRecord, *, expected_blob: bytes) -> bool:
    """Encrypt and compare-and-set the record against the ciphertext the refresh began with.

    Returns ``True`` if the durable write committed, ``False`` on a CAS miss — a peer
    rotated the stored record while our refresh was in flight, so our result is stale
    and must not overwrite theirs.
    """
    blob = crypto.encrypt(
        record.to_storage_json().encode("utf-8"),
        aad=record.connection_id,
    )
    return await token_store().put(
        record.connection_id,
        blob,
        expected_blob=expected_blob,
        session_expires_at=session_expires_at_for(record),
    )


async def _load(connection_id: str) -> tuple[ConnectionRecord, bytes]:
    """Load the record together with the ciphertext it decrypted from.

    The ciphertext is the CAS handle for a later write-back.
    """
    try:
        return await load_record_with_blob(connection_id)
    except ConnectionNotFoundError as exc:
        raise ConnectorConnectionError(
            f"connection {connection_id} not found",
            connection_id=connection_id,
        ) from exc


# -- Keep-alive ------------------------------------------------------------

# Monotonic time of this process's last write of each connection (a keep-alive put or a refresh
# write-back). Read and written from more than one thread without a lock: a race costs one extra put.
_last_written: dict[str, float] = {}

KEEP_ALIVE_MAX_INTERVAL = timedelta(hours=24)


def reset_keep_alive_stamps() -> None:
    """Forget every in-process write stamp (tests)."""
    _last_written.clear()


def _keep_alive_interval() -> timedelta:
    return min(KEEP_ALIVE_MAX_INTERVAL, connector_engine_config().max_session_ttl / 2)


def _monotonic() -> float:
    return time.monotonic()


def _stamp_written(connection_id: str) -> None:
    _last_written[connection_id] = _monotonic()


async def _keep_alive(connection_id: str, record: ConnectionRecord, blob: bytes) -> None:
    """Move the session expiry of a record served without a write, at most once per interval.

    The store resets a record's session expiry only when it is written, so a record that is used but
    never written would lapse however much it is used. This puts the SAME sealed blob back through
    the compare-and-set (never a re-encryption: the stored ciphertext stays byte for byte, so every
    other writer's compare-and-set still matches), unless this process wrote it within the interval
    or another process claimed the interval's write through the Redis marker. A ``False`` put means
    another writer changed the blob meanwhile and reset the expiry itself; a store error is logged
    at WARNING and the credential is still served.
    """
    interval = _keep_alive_interval()
    now = _monotonic()
    last = _last_written.get(connection_id)
    if last is not None and now - last < interval.total_seconds():
        return
    _last_written[connection_id] = now
    if not await claim_keep_alive(connection_id, max(1, int(interval.total_seconds()))):
        return
    try:
        await token_store().put(
            connection_id,
            blob,
            expected_blob=blob,
            session_expires_at=session_expires_at_for(record),
        )
    except Exception:
        logger.warning(
            "connectors: keep-alive write of %s failed; serving the credential",
            connection_id,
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
    peer, _ = await _load(connection_id)
    return _serve_peer(peer)


def _serve_peer(peer: ConnectionRecord) -> ConnectionRecord:
    """Resolve the record to serve when our refresh was fenced out by a peer."""
    if peer.state == "connected":
        return _served(peer)
    raise refusal_of_state(peer)


def refusal_of_state(record: ConnectionRecord) -> ConnectorStateRefusedError:
    """The typed error of a record in a refusing state (``revoked``, ``error`` or ``expired``)."""
    connection_id = record.connection_id
    if record.state == "revoked":
        return ConnectorReconnectRequiredError(
            f"connection {connection_id} requires reconnect", connection_id=connection_id
        )
    if record.state == "error":
        return ConnectorErroredError(
            f"connection {connection_id} is in error: {record.state_error}", connection_id=connection_id
        )
    return ConnectorRefreshFailingError(
        f"connection {connection_id} is expired and its refresh is failing", connection_id=connection_id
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
        return get_connector(record.connector_id).connector
    except KeyError as exc:
        # The item that ships the connector was uninstalled since this connection was created —
        # there is no sign-in to drive the refresh.
        raise ConnectorConnectionError(
            not_installed_message(record.connector_id), connection_id=record.connection_id
        ) from exc


async def _errored(record: ConnectionRecord, started_blob: bytes, reason: str) -> ConnectionRecord:
    """Persist ``error`` with ``reason`` as its text (compare-and-set) and raise; a lost race serves the peer."""
    errored = record.rewritten({"state": "error", "state_error": reason})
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
    record.state = "expired"
    if not await _persist(record, expected_blob=started_blob):
        return await _serve_rotated_peer(connection_id)
    # Arm the circuit breaker so the next tool calls fail fast for the
    # cooldown window instead of each re-burning the full retry budget.
    await open_refresh_cooldown(connection_id)
    logger.warning(
        "connectors: refresh transient budget exhausted for %s",
        connection_id,
    )
    raise ConnectorRefreshFailingError(
        f"transient refresh failures exhausted budget ({TRANSIENT_RETRY_BUDGET}) for {connection_id}",
        connection_id=connection_id,
    ) from cause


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
            return await _errored(record, started_blob, f"refresh failed with {exc.reason}")
        return await _transient_failure(record, started_blob, attempt, exc)

    # Success. Write the new access token and any rotated refresh token in
    # the same record. The write is a compare-and-set: if a peer already
    # rotated the record while ours was in flight, serve the peer's record
    # rather than overwrite it with our (now superseded) tokens.
    _apply_refreshed_tokens(record, token_resp)
    if not await _persist(record, expected_blob=started_blob):
        return await _serve_rotated_peer(connection_id)
    _stamp_written(connection_id)
    # Recovery: drop any breaker a prior failing run left so a fresh token
    # already inside the safety margin is not fast-failed by a live cooldown.
    await clear_refresh_cooldown(connection_id)
    return _served(record)


async def _refresh(record: ConnectionRecord, started_blob: bytes) -> ConnectionRecord:
    """Drive the upstream OAuth refresh and persist the result.

    Must run under :func:`connection_lock`.

    Always refreshes — both callers have already decided a refresh is needed
    (the freshness gate lives in :func:`serve_record` under the lock;
    :func:`force_refresh` is invoked after an upstream 401 told us the token is
    dead despite the local clock). On transient failures — the token endpoint's or
    discovery's — it retries with exponential backoff up to :data:`TRANSIENT_RETRY_BUDGET`.

    The grant is refreshed the way it was obtained (:func:`authorization.resolve_for_grant`); a
    grant that belongs to another authorization server than the sign-in now names, a record with no
    refresh token, and a grant with no client to refresh it with (no vendor app, a dead or removed
    stored client) each write ``error`` before anything is sent. The client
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
        return await _finish_section(lambda: _errored(record, started_blob, "the grant has no refresh token"))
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


def _apply_refreshed_tokens(record: ConnectionRecord, token_resp: oauth_client.TokenResponse) -> None:
    """Write the refresh result onto the record.

    The refreshed access token and its expiry, any rotated refresh token (rotation-style providers),
    the ``connected`` state, and any newly granted scopes are written onto the record.
    """
    record.access_token = SecretStr(token_resp.access_token)
    record.access_token_expires_at = token_resp.expires_at
    if token_resp.refresh_token:
        record.refresh_token = SecretStr(token_resp.refresh_token)
    record.state = "connected"
    if token_resp.granted_scopes:
        record.granted_scopes = list(token_resp.granted_scopes)


# -- Public API -----------------------------------------------------------


async def serve_record(
    connection_id: str,
    *,
    allow_refresh: bool = True,
    loaded: tuple[ConnectionRecord, bytes] | None = None,
) -> ConnectionRecord | None:
    """The record of ``connection_id`` as it is served now: a form record, or an OAuth one with a fresh token.

    A ``revoked`` or ``error`` record raises its state's error. A ``connected`` OAuth record with a
    fresh token is served without the lock; otherwise (its token due, or the record ``expired``)
    the slow path runs through the refresh owner: under :func:`connection_lock` it re-loads the
    record and refreshes only if still needed. A record served without a write to a caller that
    may refresh is kept alive (:func:`_keep_alive`).

    ``allow_refresh=False`` makes the resolution read-only for an idempotent caller (the
    single-connection reachability probe): serve a record that needs no refresh, else return
    ``None``. It never takes the lock, drives an upstream refresh, persists anything, or opens the
    refresh cooldown breaker — a read must not mutate the connection.

    ``loaded`` is the record and ciphertext the caller already read of ``connection_id``; it is served
    in place of a first read, so a use reads the store once.
    """
    while True:
        record, blob = loaded if loaded is not None else await _load(connection_id)
        loaded = None
        if record.state in ("revoked", "error"):
            if not allow_refresh:
                return None
            raise refusal_of_state(record)
        if record.kind == "form":
            if allow_refresh:
                await _keep_alive(connection_id, record, blob)
            return record
        if not allow_refresh:
            return _served(record) if _is_fresh(record) else None
        if _is_fresh(record):
            await _keep_alive(connection_id, record, blob)
            return _served(record)

        result = await refresh_owner.run(connection_id, lambda: _resolve_oauth_refresh(connection_id))
        if not isinstance(result, refresh_owner.ResolveAgain):
            return result


async def _resolve_oauth_refresh(connection_id: str) -> ConnectionRecord:
    """The OAuth slow path: refresh under the connection lock, guarded by the cooldown breaker.

    Fast-fail on a live refresh-cooldown breaker before even queueing on the lock (so a
    failing connection cannot re-burn the full retry budget on every call and stampede
    the lock-timeout waiters behind it), then under the lock re-load and re-check
    freshness/cooldown/reconnect before driving :func:`_refresh`.
    """
    if await refresh_cooldown_active(connection_id):
        raise ConnectorRefreshFailingError(
            f"connection {connection_id} is in refresh cooldown after a failing refresh",
            connection_id=connection_id,
        )

    async with connection_lock(connection_id):
        record, started_blob = await _load(connection_id)
        if record.state in ("revoked", "error"):
            raise refusal_of_state(record)
        if _is_fresh(record):
            return _served(record)
        # A peer may have opened the breaker while we waited for the lock.
        if await refresh_cooldown_active(connection_id):
            raise ConnectorRefreshFailingError(
                f"connection {connection_id} is in refresh cooldown after a failing refresh",
                connection_id=connection_id,
            )
        return await _refresh(record, started_blob)


async def force_refresh(
    connection_id: str,
    *,
    failed_access_token: str | None = None,
) -> ConnectionRecord:
    """Drive an upstream OAuth refresh once and return the fresh credential.

    Called by the MCP tool-call adapter when a managed server returns the
    ``token_expired`` sentinel — the cached token raced a cross-replica rotation
    and the adapter needs a guaranteed-fresh token before its one retry. Runs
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
        record, started_blob = await _load(connection_id)
        if record.kind == "form":
            raise RuntimeError(
                f"force_refresh called on form connection {connection_id} — a form connection has no token to refresh"
            )
        # A ``revoked`` or ``error`` record cannot be revived by another exchange; fail fast
        # before the token fence or cooldown so a known-dead token is never burned and the
        # terminal state is not re-persisted.
        if record.state in ("revoked", "error"):
            raise refusal_of_state(record)
        if failed_access_token is not None and record.access_token is not None:
            current = record.access_token.get_secret_value()
            if current != failed_access_token:
                # A peer rotated the token while we waited for the lock; serve
                # (or raise on) its record rather than refreshing again.
                return _serve_peer(record)
        if await refresh_cooldown_active(connection_id):
            raise ConnectorRefreshFailingError(
                f"connection {connection_id} is in refresh cooldown after a failing refresh",
                connection_id=connection_id,
            )
        return await _refresh(record, started_blob)


SCOPES_WANTED_MAX = 50


async def note_scopes_wanted(connection_id: str, scopes: list[str]) -> bool:
    """Add ``scopes`` to the record's ``scopes_wanted`` (the union, in order, without duplicates).

    The next reconnect asks for them. Returns whether a write committed: nothing new, a union past
    :data:`SCOPES_WANTED_MAX` (logged at WARNING) and a compare-and-set lost twice (logged at WARNING;
    the next scope challenge notes them again) write nothing. The state is not touched. A store
    error propagates.
    """
    async with connection_lock(connection_id):
        for attempt in (1, 2):
            record, blob = await _load(connection_id)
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
            if await _persist(record, expected_blob=blob):
                _stamp_written(connection_id)
                return True
            if attempt == 1:
                logger.info(
                    "connectors: noting wanted scopes of %s lost the compare-and-set; retrying once", connection_id
                )
    logger.warning(
        "connectors: noting wanted scopes of %s lost the compare-and-set twice; not noted this time", connection_id
    )
    return False
