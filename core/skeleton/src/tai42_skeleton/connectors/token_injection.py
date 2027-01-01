"""Connector-specific auth glue for managed MCP requests: the one seam calls and listings go through.

The general tool-call dispatch lives in
``tai42_skeleton.tools.adapters.mcp_tool_to_func``; this module holds the parts that
are specific to connector-managed entries: the check that a credential goes only to
its connector's own server, taking the connection the call's dispatch bound and
injecting it into the request — an OAuth token (http Bearer header or stdio ``_meta``
field) or, for a form connection, its fields where each field's ``target`` says (http
headers or stdio ``env``) — recognising an expired token's marker, an HTTP 401 and a
scope challenge, and the forced refresh of a call whose token expired, which is not sent again
(:func:`with_managed_auth`). A connection's act lists a managed entry through the same check
and preparation (:mod:`tai42_skeleton.connectors.managed_listing`).

``is_managed`` (immutable on the config) gates every connector branch. The
empty-token guard (OAuth-only — a form credential legitimately has no token)
and the transport allowlist are load-bearing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, NoReturn
from weakref import WeakKeyDictionary

import mcp
from mcp.shared.exceptions import McpError
from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.call import NoCallConnectionError, call_connection
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectorRef, ResolvedConnection
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.errors import (
    ClientDisconnectedError,
    ClientRequestNotRunError,
    ErrorKind,
    error_kind,
    is_transport_error,
)
from tai42_contract.manifest import TaiMCPConfig, clean_header_value
from tai42_contract.tools import FailureState, note_failure_state, note_retry_in_vain
from tai42_kit.clients.impl.mcp import FastMCPClient

from tai42_skeleton.connectors.command_entry import entry_transport
from tai42_skeleton.connectors.entry_settings import entry_settings
from tai42_skeleton.connectors.oauth.discovery import parse_www_authenticate
from tai42_skeleton.connectors.providers.registry import get_connector
from tai42_skeleton.connectors.runtime.http_status import (
    CREDENTIAL_REFUSED_STATUSES,
    mcp_http_response,
    mcp_http_status,
)
from tai42_skeleton.connectors.runtime.own_server import own_server_refusal
from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorAuthExpiredError,
    ConnectorConnectionError,
    ConnectorInsufficientScopeError,
    force_refresh,
    note_scopes_wanted,
)
from tai42_skeleton.connectors.runtime.resolver import resolve_connection
from tai42_skeleton.connectors.settings import connector_adapter_settings
from tai42_skeleton.connectors.structured_errors import extract_connector_error_payload, is_token_expired
from tai42_skeleton.runs.connections_used import note_connection_used

logger = logging.getLogger(__name__)


class McpDispatchError(Exception):
    """The remote MCP tool call was refused or did not yield a usable result.

    Raised only from the call seam (:func:`with_managed_auth`) — the single point that performs the
    remote ``tools/call`` — for whatever ended the request on its session: a protocol error or
    timeout, an HTTP error status, a response the calling SDK refuses; and for a connect the server
    answered with a 401 or a 403. It carries the entry title, the tool name and the failure's error
    kind, and chains the original failure as ``__cause__``.

    A dedicated type so the dispatch seam types exactly the remote-call failures into a
    structured tool-error result, while a local misconfiguration (an empty resolved token, a
    missing connector ref) or a force-refresh failure — neither a remote-call failure — still
    propagates raw and raises loudly. A lost or unbuildable session raises
    :class:`ClientDisconnectedError` instead.
    """

    def __init__(self, title: str, tool_name: str, kind: ErrorKind) -> None:
        """Record the MCP entry ``title``, the ``tool_name`` whose remote call failed, and the failure's ``kind``."""
        super().__init__(f"remote MCP tool call {tool_name!r} on {title!r} failed")
        self.title = title
        self.tool_name = tool_name
        self.__tai_error_kind__ = kind


# The ``_meta`` token key is the cross-repo wire contract with the
# connector-launched servers. It is read from settings lazily (never at
# import), so a ``.env`` override applied by the CLI bootstrap and a changed
# setting take effect at the next call.
def _meta_token_key() -> str:
    return connector_adapter_settings().meta_token_key


def __getattr__(name: str) -> object:
    # Expose the settings-backed wire value as a module attribute for importers
    # (``from token_injection import CONNECTOR_META_TOKEN_KEY``) while deferring the
    # settings read to each access (after the CLI env bootstrap)
    # rather than running it at import — mirrors ``app.instance``'s lazy ``app``.
    if name == "CONNECTOR_META_TOKEN_KEY":
        return _meta_token_key()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# -- The connector's own server ------------------------------------------------


def require_own_server(config: TaiMCPConfig) -> ConnectorDescriptor | None:
    """Refuse a managed entry whose ``url`` is not its connector's own server, before any credential is touched.

    Returns the connector the entry was checked against, or ``None`` when the entry is not checked
    (not managed, the entry of an item that uses another item's connector, or not talking to a
    ``url``: a stdio entry's and a command server's token goes to a process launched from its own command). The
    connector is the committed registry's, whatever a reload is building. A refusal is logged at
    ERROR and raised as :class:`ConnectorConnectionError`, whose message names the entry and its
    connector and says the repair.
    """
    ref = config.managed
    if ref is None or ref.sub_service is None or entry_transport(config) != "http":
        return None
    try:
        descriptor: ConnectorDescriptor | None = get_connector(ref.connector_id).descriptor
    except KeyError:
        descriptor = None
    reason = own_server_refusal(config, descriptor)
    if reason is None:
        return descriptor
    message = (
        f"MCP entry {config.title!r} carries the reference of connector {ref.connector_id} but {reason}, "
        "so no credential is sent to it; remove the reference from this entry"
    )
    logger.error("connectors: %s", message)
    raise ConnectorConnectionError(message, connection_id=None)


# -- Managed auth -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ManagedAuth:
    """A resolved connection as a managed request's transport takes it.

    ``access_token`` for a connection that has one (the http ``Authorization: Bearer`` header or the
    stdio ``_meta`` token field); else its fields where each field's ``target`` says — ``headers`` on
    http, ``env`` on a stdio launch; neither for a connection with no credential. ``connection_id``
    names the connection served.
    """

    connection_id: str
    access_token: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)


def managed_auth_of(resolved: ResolvedConnection) -> ManagedAuth:
    """The injection of a ``resolved`` connection: its access token, else its fields by their targets.

    A field is sent under its declared name, its declared prefix before its value. A field its way does
    not declare has no target: an ``external`` way's, which its exchange yielded, is not sent; any
    other is refused. A value that is no legal header value is refused, naming the field and never the
    value.
    """
    credential = resolved.credential
    if credential.access_token is not None:
        return ManagedAuth(connection_id=resolved.id, access_token=credential.access_token.get_secret_value())
    way = get_connector(resolved.connector_id).descriptor.way(resolved.way)
    specs = {} if way is None else {spec.key: spec for spec in way.credential.fields}
    headers: dict[str, str] = {}
    env: dict[str, str] = {}
    for key, value in credential.fields.items():
        spec = specs.get(key)
        if spec is None:
            if way is not None and way.credential.kind == "external":
                continue
            raise ConnectorConnectionError(
                f"connection {resolved.id} holds {key}, which way {resolved.way} of connector "
                f"{resolved.connector_id} does not declare",
                connection_id=resolved.id,
            )
        name = spec.name or key
        if spec.target == "env":
            env[name] = f"{spec.prefix}{value.get_secret_value()}"
            continue
        try:
            cleaned = clean_header_value(value.get_secret_value(), f"the field {key}")
        except ValueError as exc:
            raise ConnectorConnectionError(
                f"connection {resolved.id}: {exc}; reconnect it with a corrected value", connection_id=resolved.id
            ) from exc
        headers[name] = f"{spec.prefix}{cleaned}"
    return ManagedAuth(connection_id=resolved.id, headers=headers, env=env)


def _refuse_a_sub_service_not_enabled(resolved: ResolvedConnection, ref: ConnectorRef) -> None:
    if ref.sub_service is not None and ref.sub_service not in resolved.enabled_sub_services:
        raise ConnectionRefusedByResolverError(
            f"connection {resolved.id} of {resolved.connector_id} does not enable {ref.sub_service}"
        )


async def _connection_of_call(connector_id: str, connection: str | None) -> ResolvedConnection:
    """The connection the call's dispatch bound; where it bound none, the acting principal's, resolved and noted here.

    ``connection`` is the one the call names, of a ``many`` connector.
    """
    try:
        return call_connection()
    except NoCallConnectionError:
        # An extension that names the connection itself, or a tool run outside any dispatch of its name.
        resolved = await resolve_connection(connector_id, acting_principal(), connection)
        note_connection_used(resolved)
        return resolved


async def connection_served(config: TaiMCPConfig, *, connection: str | None = None) -> ResolvedConnection:
    """The call's connection (:func:`_connection_of_call`), refused where it does not enable the entry's sub-service."""
    ref = require_managed(config)
    resolved = await _connection_of_call(ref.connector_id, connection)
    _refuse_a_sub_service_not_enabled(resolved, ref)
    return resolved


def auth_to_send(config: TaiMCPConfig, resolved: ResolvedConnection) -> ManagedAuth:
    """The credential a request of the managed ``config`` sends of ``resolved``, an empty access token refused."""
    auth = managed_auth_of(resolved)
    if auth.access_token is not None:
        _reject_empty_token(auth, require_managed(config))
    return auth


async def _resolve_for_config(config: TaiMCPConfig, *, connection: str | None = None) -> ManagedAuth | None:
    """The credential the entry's request is sent with: of the call's connection (:func:`_connection_of_call`)."""
    if config.managed is None:  # is_managed ≡ managed is not None
        return None
    return auth_to_send(config, await connection_served(config, connection=connection))


async def _force_refresh(config: TaiMCPConfig, served: ManagedAuth, failed_access_token: str | None) -> None:
    require_own_server(config)
    await force_refresh(served.connection_id, failed_access_token=failed_access_token)


def require_managed(config: TaiMCPConfig) -> ConnectorRef:
    """The connector ref of a managed entry.

    The connector branches are gated on ``is_managed``, so a missing ref here is a caller bug that fails loudly.
    """
    if config.managed is None:
        raise RuntimeError(f"config {config.title!r} is not connector-managed")
    return config.managed


def _reject_empty_token(auth: ManagedAuth, ref: ConnectorRef) -> None:
    """Refuse a ManagedAuth with no access_token — never send an unauthenticated request as if it were authenticated."""
    if not auth.access_token:
        raise RuntimeError(
            f"resolved ManagedAuth has empty access_token for connection_id={auth.connection_id} "
            f"sub_service={ref.sub_service}",
        )


# -- Token injection ----------------------------------------------------------


def _merge_http_auth(config: TaiMCPConfig, auth: ManagedAuth) -> TaiMCPConfig:
    """Return a copy of ``config`` with ``Authorization: Bearer …`` merged in.

    Header keys are lowercased to dedupe against any manifest-supplied header
    (HTTP names are case-insensitive, dicts are not).
    """
    raw_headers = config.config.headers or {}
    merged = {k.lower(): v for k, v in raw_headers.items()}
    merged["authorization"] = f"Bearer {auth.access_token}"
    new_inner = config.config.model_copy(update={"headers": merged})
    return config.model_copy(update={"config": new_inner})


def _merge_http_headers(config: TaiMCPConfig, headers: dict[str, str]) -> TaiMCPConfig:
    """Return a copy of ``config`` with a form connection's ``headers`` merged in (http transport).

    Keys are lowercased to dedupe against manifest-supplied headers.
    """
    raw_headers = config.config.headers or {}
    merged = {k.lower(): v for k, v in raw_headers.items()}
    for key, value in headers.items():
        merged[key.lower()] = value
    new_inner = config.config.model_copy(update={"headers": merged})
    return config.model_copy(update={"config": new_inner})


def _merge_stdio_env(config: TaiMCPConfig, env: dict[str, str]) -> TaiMCPConfig:
    """Return a copy of ``config`` with a form connection's ``env`` merged into the stdio launch env.

    The connection's values override the static env of the entry.
    """
    raw_env = config.config.env or {}
    merged = {**raw_env, **env}
    new_inner = config.config.model_copy(update={"env": merged})
    return config.model_copy(update={"config": new_inner})


# Transports with a token-injection path: a Bearer header for http, JSON-RPC ``_meta`` for
# stdio and a command server.
_MANAGED_TRANSPORTS = frozenset({"stdio", "http", "sandbox"})


def check_managed_transport(config: TaiMCPConfig, transport: str) -> None:
    """Allow managed entries only on transports with a token-injection path."""
    if config.is_managed and transport not in _MANAGED_TRANSPORTS:
        raise RuntimeError(
            f"managed transport {transport!r} is not supported; connector-"
            "managed entries must be http (header auth), stdio or sandbox (_meta auth)."
        )


def prepare_managed_request(
    config: TaiMCPConfig,
    auth: ManagedAuth | None,
    transport: str,
) -> tuple[TaiMCPConfig, dict | None]:
    """Return ``(effective_config, meta)`` for one dispatch.

    ``auth is None`` → inject nothing: a non-managed entry. ``auth.access_token`` set →
    stdio ``_meta`` token / http Bearer header. ``auth`` with no token → merge its
    headers (http) or env (stdio), none for a connection with no credential.
    """
    if auth is None:
        return config, None
    if auth.access_token is not None:
        if transport == "stdio":
            return config, {_meta_token_key(): auth.access_token}
        # transport == "http" — unsupported transports rejected by the pre-flight.
        return _merge_http_auth(config, auth), None
    # Transport-matched: the connector's field targets match its sub-services' channel.
    if transport == "stdio":
        return _merge_stdio_env(config, auth.env), None
    return _merge_http_headers(config, auth.headers), None


# -- The seam: every managed request is prepared and its auth failure handled here --

# An RFC 6749 scope token (section 3.3 ``scope-token``).
_SCOPE_TOKEN_RE = re.compile(r"^[\x21\x23-\x5b\x5d-\x7e]+$")


class TokenExpired:
    """A request's outcome meaning the access token it carried has expired (a 401, or the marker)."""

    def __init__(self, cause: BaseException | None) -> None:
        """Keep the 401, or ``None`` for the marker."""
        self.cause = cause

    @property
    def state(self) -> FailureState:
        """What is known of the request: its tool answered the marker, was never reached, or perhaps ran."""
        if self.cause is None:
            return FailureState.RAN
        never_reached = isinstance(self.cause, ClientRequestNotRunError)
        return FailureState.NEVER_REACHED if never_reached else FailureState.NOT_KNOWN


def _sent_token(config: TaiMCPConfig, auth: ManagedAuth | None) -> str | None:
    """The access token a request of ``config`` carries: a managed OAuth credential's, else ``None``."""
    if config.managed is None or auth is None or not auth.access_token:
        return None
    return auth.access_token


def _scope_challenge(exc: BaseException) -> list[str] | None:
    """The scopes of a 403 ``insufficient_scope`` Bearer challenge in ``exc``'s chain, or ``None``.

    The scopes are the challenge's ``scope`` in its order (possibly none); a token outside the RFC 6749
    scope-token grammar is dropped with a WARNING.
    """
    response = mcp_http_response(exc)
    if response is None or response.status_code != 403:
        return None
    headers = getattr(response, "headers", None)
    challenge = parse_www_authenticate(headers.get("www-authenticate") if headers is not None else None)
    if challenge is None or challenge.error != "insufficient_scope":
        return None
    scopes: list[str] = []
    for token in challenge.scope or ():
        if _SCOPE_TOKEN_RE.match(token):
            scopes.append(token)
        else:
            logger.warning("connectors: dropped a scope token outside the RFC 6749 grammar: %r", token)
    return list(dict.fromkeys(scopes))


def _insufficient_scope(config: TaiMCPConfig, auth: ManagedAuth, scopes: list[str]) -> ConnectorInsufficientScopeError:
    ref = require_managed(config)
    return ConnectorInsufficientScopeError(
        connection_id=auth.connection_id, connector_id=ref.connector_id, sub_service=ref.sub_service, scopes=scopes
    )


async def _close_sessions(mcp_client: FastMCPClient, dump: dict, what: str) -> None:
    """Close the pooled sessions keyed by ``dump``, one per connection scope that called with it.

    One a call still holds closes when that call ends. A failing close is logged and never replaces the outcome.
    """
    # The pool reads an identity back from its JSON.
    identity = json.loads(json.dumps({"config": dump}))
    try:
        await mcp_client.close_where(lambda pooled: pooled == identity)
    except Exception:
        logger.warning("failed to close a pooled MCP session %s", what, exc_info=True)


# The config each connection's latest request on an entry was keyed on, by the entry's title and the
# connection's id. Kept per event loop, as the client pools its sessions.
_keyed_on: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str], dict]] = WeakKeyDictionary()


def _superseded_session(config: TaiMCPConfig, auth: ManagedAuth | None, dump: dict) -> dict | None:
    """The key of the sessions this request's ``dump`` takes the place of, or ``None``.

    A renewed token or a corrected field on http, and a changed field on stdio, key a session of their
    own; a stdio token travels in ``_meta`` and keys none.
    """
    if auth is None:
        return None
    keyed_on = _keyed_on.setdefault(asyncio.get_running_loop(), {})
    connection = (config.title, auth.connection_id)
    before = keyed_on.get(connection)
    keyed_on[connection] = dump
    return None if before == dump else before


async def _on_scope_challenge(
    config: TaiMCPConfig,
    auth: ManagedAuth,
    dump: dict,
    mcp_client: FastMCPClient,
    scopes: list[str],
    exc: BaseException,
) -> NoReturn:
    """A call's scope challenge: end its credential's sessions, note the scopes for a reconnect, raise the outcome.

    No refresh and no second request (a refresh cannot widen a grant). A store error while noting is
    logged at ERROR and does not change the call's answer.
    """
    await _close_sessions(mcp_client, dump, f"of {config.title!r} that carried a scope challenge")
    if scopes:
        try:
            await note_scopes_wanted(auth.connection_id, scopes)
        except Exception:
            logger.error(
                "connectors: noting the scopes connection %s wants failed; the call still answers insufficient_scope",
                auth.connection_id,
                exc_info=True,
            )
    raise _insufficient_scope(config, auth, scopes) from exc


def failure_kind(exc: Exception) -> ErrorKind:
    """The kind of a failed remote call: its protocol's or transport's own, else ``upstream_error``."""
    if isinstance(exc, McpError) or is_transport_error(exc):
        return error_kind(exc)
    return ErrorKind.UPSTREAM_ERROR


async def _call_once(
    config: TaiMCPConfig,
    auth: ManagedAuth | None,
    transport: str,
    mcp_client: FastMCPClient,
    run: Callable[[Any, dict | None], Awaitable[mcp.types.CallToolResult]],
    tool_name: str,
) -> mcp.types.CallToolResult | TokenExpired:
    """One request of a call, its outcome classified before any error-kind reading.

    A 401 in the failure's chain, or the ``token_expired`` marker in the result, of a request that
    carried a managed access token is "token expired" — also when the client wrapped the 401 as a
    connect failure. A 403 scope challenge raises :class:`ConnectorInsufficientScopeError`. A lost or
    unbuildable session raises :class:`ClientDisconnectedError`, but for a connect the server refused
    with a 401 or a 403; that one and any other failure of the remote call are wrapped as
    :class:`McpDispatchError`. The sessions an older credential of the same connection keyed, in every
    connection scope, are closed once the request has ended, whatever its outcome.
    """
    effective, meta = prepare_managed_request(config, auth, transport)
    dump = effective.model_dump()
    token = _sent_token(config, auth)
    superseded = _superseded_session(config, auth, dump)
    try:
        async with AsyncExitStack() as held:
            client = await held.enter_async_context(mcp_client.current(config=dump))
            result = await run(client, meta)
    except Exception as exc:
        if token is not None:
            if mcp_http_status(exc) == 401:
                return TokenExpired(exc)
            scopes = _scope_challenge(exc)
            if scopes is not None and auth is not None:
                await _on_scope_challenge(config, auth, dump, mcp_client, scopes, exc)
        if isinstance(exc, ClientDisconnectedError):
            if mcp_http_status(exc) not in CREDENTIAL_REFUSED_STATUSES:
                raise
            raise McpDispatchError(config.title, tool_name, ErrorKind.UPSTREAM_ERROR) from exc
        raise McpDispatchError(config.title, tool_name, failure_kind(exc)) from exc
    finally:
        if superseded is not None:
            await _close_sessions(mcp_client, superseded, "superseded by a newer credential of its connection")
    if token is not None and is_token_expired(extract_connector_error_payload(result)):
        return TokenExpired(None)
    return result


async def with_managed_auth(
    config: TaiMCPConfig,
    transport: str,
    mcp_client: FastMCPClient,
    run: Callable[[Any, dict | None], Awaitable[mcp.types.CallToolResult]],
    *,
    tool_name: str,
    connection: str | None = None,
) -> mcp.types.CallToolResult:
    """Run one tool call of ``config`` with its managed credential: where a call over an MCP client is prepared.

    ``run(client, meta)`` is the request on the pooled session. The entry is checked against its
    connector's server first, then the call's connection is merged (:func:`prepare_managed_request`).
    "Token expired" (:func:`_call_once`) is handled by :func:`with_token_refresh`. A 401
    for a non-managed or form entry is a failed call, and a 403 is never treated as expiry.
    ``connection`` is the one the call names.
    """
    require_own_server(config)
    auth = await _resolve_for_config(config, connection=connection)
    return await with_token_refresh(
        config, auth, lambda sent: _call_once(config, sent, transport, mcp_client, run, tool_name)
    )


async def with_token_refresh[A: ManagedAuth | None](
    config: TaiMCPConfig,
    auth: A,
    once: Callable[[A], Awaitable[mcp.types.CallToolResult | TokenExpired]],
) -> mcp.types.CallToolResult:
    """Send a call by ``once`` with ``auth``; where its access token has expired, refresh it, fenced on that token.

    The call itself is not sent again: what is known of it is noted
    (:func:`~tai42_contract.tools.note_failure_state`) before the refresh, whose own failure says nothing of the
    call, and :class:`ConnectorAuthExpiredError` is raised. A refresh that fails leaves no token to send the call
    with again, which is noted (:func:`~tai42_contract.tools.note_retry_in_vain`) as its failure is raised.
    """
    outcome = await once(auth)
    if not isinstance(outcome, TokenExpired):
        return outcome
    note_failure_state(outcome.state)
    managed = require_managed(config)
    assert auth is not None  # noqa: S101 a token expiry is read only of a request that carried a token
    try:
        await _force_refresh(config, auth, _sent_token(config, auth))
    except Exception:
        note_retry_in_vain()
        raise
    expired = ConnectorAuthExpiredError(
        connection_id=auth.connection_id,
        connector_id=managed.connector_id,
        sub_service=managed.sub_service,
        state=outcome.state,
    )
    logger.info(
        "connectors: token expired from %s/%s (connection_id=%s): %s",
        managed.connector_id,
        managed.sub_service,
        auth.connection_id,
        expired,
    )
    raise expired from outcome.cause


async def call_with_auth(
    config: TaiMCPConfig,
    transport: str,
    tool_name: str,
    arguments: Any,
    mcp_client: FastMCPClient,
    *,
    connection: str | None = None,
) -> mcp.types.CallToolResult:
    """One MCP tool call through :func:`with_managed_auth`, under the call timeout in force for the entry.

    ``connection`` is the one the call names, of a ``many`` connector.
    """

    async def _call(client: Any, meta: dict | None) -> mcp.types.CallToolResult:
        return await client.call_tool_mcp(
            tool_name,
            arguments,
            meta=meta,
            timeout=entry_settings(config).call_timeout_seconds,
        )

    return await with_managed_auth(config, transport, mcp_client, _call, tool_name=tool_name, connection=connection)


async def evict_pooled_sessions(title: str, mcp_client: FastMCPClient) -> None:
    """Close every pooled MCP session of the entry ``title``, a command server's processes among them.

    A managed entry serves every principal with their own credential, so the pool holds one session
    per caller; each is the entry's by its title. A probe passes on a throwaway off-pool client, so a
    dead pooled session survives it; closing them forces each caller's next dispatch to build a
    fresh one. A session with a call running, or still connecting for one, closes when that call
    ends. Nothing is resolved. A failed close raises once every session of the entry is dropped and
    each idle one's close attempted; the reload or deregister op reports it.
    """
    keyed_on = _keyed_on.get(asyncio.get_running_loop(), {})
    for connection in [key for key in keyed_on if key[0] == title]:
        del keyed_on[connection]
    # Imported here: the command server's processes run through the app, which imports this module.
    from tai42_skeleton.connectors.command_server.process_call import end_server_processes

    try:
        await mcp_client.close_where(lambda identity: identity.get("config", {}).get("title") == title)
    finally:
        await end_server_processes(title)
