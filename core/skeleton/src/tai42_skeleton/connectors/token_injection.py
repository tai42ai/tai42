"""Connector-specific auth glue for managed MCP requests: the one seam calls and listings go through.

The general tool-call dispatch lives in
``tai42_skeleton.tools.adapters.mcp_tool_to_func``; this module holds the parts that
are specific to connector-managed entries: the check that a credential goes only to
its connector's own server, resolving the acting principal's connection of the entry's
connector (the resolver, per request) and injecting it into the request — an OAuth token
(http Bearer header or stdio ``_meta`` field) or, for a form connection, its fields where
each field's ``target`` says (http headers or stdio ``env``) — recognising the hub's structured
error sentinel, an HTTP 401 and a
scope challenge, and the force-refresh-and-retry-once flow of a call
(:func:`with_managed_auth`). A connection's act lists a managed entry through the same check
and preparation (:mod:`tai42_skeleton.connectors.managed_listing`).

``is_managed`` (immutable on the config) gates every connector branch. The
empty-token guard (OAuth-only — a form credential legitimately has no token),
the anchored error-framing regex (anti-forgery), the transport allowlist, and
the single-retry semantics are load-bearing.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, NoReturn

import httpx
import mcp
from mcp.shared.exceptions import McpError
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectorRef, ResolvedConnection
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.errors import ClientDisconnectedError, ErrorKind, error_kind
from tai42_contract.manifest import TaiMCPConfig
from tai42_kit.clients.impl.mcp import FastMCPClient

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.connectors.oauth.discovery import parse_www_authenticate
from tai42_skeleton.connectors.providers.registry import get_connector_staged
from tai42_skeleton.connectors.runtime.http_status import mcp_http_response, mcp_http_status
from tai42_skeleton.connectors.runtime.own_server import own_server_refusal
from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorAuthExpiredError,
    ConnectorConnectionError,
    ConnectorErroredError,
    ConnectorInsufficientScopeError,
    ConnectorReconnectRequiredError,
    ConnectorRefreshFailingError,
    force_refresh,
    note_scopes_wanted,
)
from tai42_skeleton.connectors.runtime.resolver import resolve_connection, resolved_of
from tai42_skeleton.connectors.settings import connector_adapter_settings
from tai42_skeleton.manifest.transport import detect_transport
from tai42_skeleton.runs.connections_used import note_connection_used
from tai42_skeleton.settings.mcp_settings import mcp_dispatch_settings

logger = logging.getLogger(__name__)


_TOKEN_EXPIRED_CODE = "token_expired"  # noqa: S105 constant identifier, not a secret value

# Outbound structured-error codes — the client-facing half of the connector-error
# wire contract. When a managed tool call cannot proceed until the user acts, the
# adapter frames one of these (same prefix + ``{"code": ...}`` JSON the connector
# servers use) so a client recovers a machine-actionable signal via
# :func:`extract_connector_error_payload` instead of only a generic error string.
_CONNECTION_REFUSED_CODE = "connection_refused"
_RECONNECT_REQUIRED_CODE = "reconnect_required"
_REFRESH_FAILING_CODE = "refresh_failing"
_AUTH_EXPIRED_CODE = "auth_expired"
_INSUFFICIENT_SCOPE_CODE = "insufficient_scope"
_UPSTREAM_MCP_UNAVAILABLE_CODE = "upstream_mcp_unavailable"
_MCP_DISPATCH_FAILED_CODE = "mcp_dispatch_failed"


class McpDispatchError(Exception):
    """The remote MCP tool call was reached but did not yield a usable result.

    Raised only from the call seam (:func:`with_managed_auth`) — the single point that performs the
    remote ``tools/call`` — for a protocol error / timeout (``McpError``) or a response that violated
    the tool's advertised output schema (the calling SDK's validation ``RuntimeError``). It
    carries the entry title, the tool name and its own error kind (``timed_out`` for the client's
    timeout, else ``upstream_error``), and chains the original failure as ``__cause__``.

    A dedicated type so the dispatch seam types exactly the remote-call failures into a
    structured tool-error result, while a local misconfiguration (an empty resolved token, a
    missing connector ref), a force-refresh failure, or a programming error — none of which are
    remote-call failures — still propagate raw and raise loudly. A lost/evicted session raises
    :class:`ClientDisconnectedError` instead, which the one-shot reconnect handles first.
    """

    def __init__(self, title: str, tool_name: str, kind: ErrorKind) -> None:
        """Record the MCP entry ``title``, the ``tool_name`` whose remote call failed, and the failure's ``kind``."""
        super().__init__(f"remote MCP tool call {tool_name!r} on {title!r} failed")
        self.title = title
        self.tool_name = tool_name
        self.__tai_error_kind__ = kind


# The ``_meta`` token key and error prefix are the cross-repo wire contract with
# the connector-launched servers. They are read from settings lazily (never at
# import), so a ``.env`` override applied by the CLI bootstrap before the first
# tool call takes effect — settings_cache memoises the value after that.
def _meta_token_key() -> str:
    return connector_adapter_settings().meta_token_key


def _error_prefix() -> str:
    return connector_adapter_settings().error_prefix


_FRAMING_RE_CACHE: re.Pattern[str] | None = None


def _connector_error_framing_re() -> re.Pattern[str]:
    """Compiled (and memoised) framing regex for the error sentinel.

    Match the error prefix only at start-of-text or right after fastmcp's
    ``Error calling tool '<name>': `` framing — so a managed tool echoing user
    input can't forge the sentinel and trigger a phantom retry. Built on first
    use, not at import, so the prefix is read post-bootstrap.
    """
    global _FRAMING_RE_CACHE
    if _FRAMING_RE_CACHE is None:
        _FRAMING_RE_CACHE = re.compile(
            rf"^(?:Error calling tool '[^']+': )?{re.escape(_error_prefix())}",
        )
    return _FRAMING_RE_CACHE


def __getattr__(name: str) -> object:
    # Expose the settings-backed wire values as module attributes for importers
    # (``from token_injection import CONNECTOR_ERROR_PREFIX``) while deferring the
    # settings read / regex build to first access (after the CLI env bootstrap)
    # rather than running it at import — mirrors ``app.instance``'s lazy ``app``.
    if name == "CONNECTOR_META_TOKEN_KEY":
        return _meta_token_key()
    if name == "CONNECTOR_ERROR_PREFIX":
        return _error_prefix()
    if name == "_CONNECTOR_ERROR_FRAMING_RE":
        return _connector_error_framing_re()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# -- The connector's own server ------------------------------------------------


def require_own_server(config: TaiMCPConfig) -> ConnectorDescriptor | None:
    """Refuse a managed entry whose ``url`` is not its connector's own server, before any credential is touched.

    Returns the connector the entry was checked against, or ``None`` when the entry is not checked
    (not managed, the entry of an item that uses another item's connector, or not talking to a
    ``url``: a stdio entry's token goes to a process launched from the entry's own command). The
    connector comes from the registry generation in force where this runs. A refusal is logged at
    ERROR and raised as :class:`ConnectorConnectionError`, whose message names the entry and its
    connector and says the repair: installing the item again rewrites the entries it ships.
    """
    ref = config.managed
    if ref is None or ref.sub_service is None or detect_transport(config.config) != "http":
        return None
    try:
        descriptor: ConnectorDescriptor | None = get_connector_staged(ref.connector_id).connector
    except KeyError:
        descriptor = None
    reason = own_server_refusal(config, descriptor)
    if reason is None:
        return descriptor
    message = (
        f"MCP entry {config.title!r} carries the reference of connector {ref.connector_id} but {reason}, "
        "so no credential is sent to it; install the item that ships the connector again to rewrite its "
        "entries, or remove the reference from this entry"
    )
    logger.error("connectors: %s", message)
    raise ConnectorConnectionError(message, connection_id=None)


# -- Managed auth -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ManagedAuth:
    """A resolved connection as a managed request's transport takes it.

    ``access_token`` for an OAuth connection (the http ``Authorization: Bearer`` header or the stdio
    ``_meta`` token field); for a form connection, its fields where each field's ``target`` says —
    ``headers`` on http, ``env`` on a stdio launch. ``connection_id`` names the connection served.
    """

    connection_id: str
    access_token: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)


def managed_auth_of(resolved: ResolvedConnection) -> ManagedAuth:
    """The injection of a ``resolved`` connection: its access token, or its form fields by their targets."""
    credential = resolved.credential
    if credential.access_token is not None:
        return ManagedAuth(connection_id=resolved.id, access_token=credential.access_token.get_secret_value())
    way = get_connector_staged(resolved.connector_id).connector.way(resolved.way)
    targets = {} if way is None else {spec.key: spec.target for spec in way.credential.fields}
    headers: dict[str, str] = {}
    env: dict[str, str] = {}
    for key, value in credential.fields.items():
        target = targets.get(key)
        if target is None:
            raise ConnectorConnectionError(
                f"connection {resolved.id} holds {key}, which way {resolved.way} of connector "
                f"{resolved.connector_id} does not declare",
                connection_id=resolved.id,
            )
        (headers if target == "header" else env)[key] = value.get_secret_value()
    return ManagedAuth(connection_id=resolved.id, headers=headers, env=env)


def _refuse_a_sub_service_not_enabled(resolved: ResolvedConnection, ref: ConnectorRef) -> None:
    if ref.sub_service is not None and ref.sub_service not in resolved.enabled_sub_services:
        raise ConnectionRefusedByResolverError(
            f"connection {resolved.id} of {resolved.connector_id} does not enable {ref.sub_service}"
        )


async def _resolve_for_config(config: TaiMCPConfig, *, connection: str | None = None) -> ManagedAuth | None:
    """Resolve the acting principal's connection for the entry, noted on the run's row of the dispatch it serves.

    ``connection`` is the one the call names, of a ``many`` connector.
    """
    ref = config.managed
    if ref is None:  # is_managed ≡ managed is not None
        return None
    resolved = await resolve_connection(ref.connector_id, acting_principal(), connection)
    note_connection_used(resolved)
    _refuse_a_sub_service_not_enabled(resolved, ref)
    auth = managed_auth_of(resolved)
    if auth.access_token is not None:
        _reject_empty_token(auth, ref)
    return auth


async def _force_refresh(config: TaiMCPConfig, served: ManagedAuth, failed_access_token: str | None) -> ManagedAuth:
    require_own_server(config)
    ref = _require_managed(config)
    auth = managed_auth_of(
        resolved_of(await force_refresh(served.connection_id, failed_access_token=failed_access_token))
    )
    _reject_empty_token(auth, ref)
    return auth


def _require_managed(config: TaiMCPConfig) -> ConnectorRef:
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


def connector_error_payload(text: str) -> dict | None:
    """The connector structured-error payload an error's ``text`` frames, or ``None``.

    Only the anchored framing is trusted, so an echoed-back prefix in a tool's error string can't
    forge a match.
    """
    m = _connector_error_framing_re().match(text)
    if m is None:
        return None
    try:
        payload = json.loads(text[m.end() :].strip())
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) and isinstance(payload.get("code"), str) else None


def extract_connector_error_payload(response: mcp.types.CallToolResult) -> dict | None:
    """Return the connector structured-error payload, or None.

    Connector-launched servers wrap a JSON ``{"code": ...}`` payload with
    ``CONNECTOR_ERROR_PREFIX``; the first text block framing one is read
    (:func:`connector_error_payload`). Caller MUST gate on ``config.is_managed``.
    """
    if not response.isError:
        return None
    for block in response.content or []:
        text = getattr(block, "text", None)
        if not isinstance(text, str):
            continue
        payload = connector_error_payload(text)
        if payload is not None:
            return payload
    return None


def managed_auth_error_result(
    exc: ConnectorConnectionError
    | ConnectorAuthExpiredError
    | ConnectorInsufficientScopeError
    | ConnectionRefusedByResolverError,
) -> mcp.types.CallToolResult:
    """Build an error ``CallToolResult`` for a managed tool call blocked on user action.

    Covers the resolver's refusal (no connection, a refusing state, a sub-service not enabled),
    a refresh refused for good (``revoked`` or ``error``: reconnect), refresh budget exhausted, auth
    still expired after a forced refresh, an entry refused its credential, and a server's scope
    challenge (``insufficient_scope``, carrying the scopes the challenge named).

    The text carries the connector-error prefix + a ``{"code": ...}`` payload with the
    ``error_kind`` of ``exc``, so it surfaces through the same error channel as a sub-server
    connector error and a client recovers the reconnect signal via
    :func:`extract_connector_error_payload`; it also reads cleanly as prose.
    """
    if isinstance(exc, ConnectionRefusedByResolverError):
        payload: dict[str, Any] = {
            "code": _CONNECTION_REFUSED_CODE,
            "message": str(exc),
            "error_kind": error_kind(exc),
        }
        text = f"{_error_prefix()}{json.dumps(payload)}"
        return mcp.types.CallToolResult(isError=True, content=[mcp.types.TextContent(type="text", text=text)])
    if isinstance(exc, (ConnectorReconnectRequiredError, ConnectorErroredError)):
        code = _RECONNECT_REQUIRED_CODE
    elif isinstance(exc, ConnectorRefreshFailingError):
        code = _REFRESH_FAILING_CODE
    elif isinstance(exc, ConnectorAuthExpiredError):
        code = _AUTH_EXPIRED_CODE
    elif isinstance(exc, ConnectorInsufficientScopeError):
        code = _INSUFFICIENT_SCOPE_CODE
    else:  # a bare ConnectorConnectionError (the connection is missing, or the entry is refused)
        code = _RECONNECT_REQUIRED_CODE
    payload = {
        "code": code,
        "message": str(exc),
        "error_kind": error_kind(exc),
        "connection_id": exc.connection_id,
    }
    for attr in ("connector_id", "sub_service"):  # present on the expired and scope errors
        value = getattr(exc, attr, None)
        if value is not None:
            payload[attr] = value
    if isinstance(exc, ConnectorInsufficientScopeError):
        payload["scopes"] = list(exc.scopes)
    text = f"{_error_prefix()}{json.dumps(payload)}"
    return mcp.types.CallToolResult(isError=True, content=[mcp.types.TextContent(type="text", text=text)])


def upstream_mcp_unavailable_result(config: TaiMCPConfig) -> mcp.types.CallToolResult:
    """Build an error ``CallToolResult`` for an upstream MCP whose pooled session died.

    It did not come back on the one-shot reconnect.

    Mirrors :func:`managed_auth_error_result`'s envelope — the connector-error
    prefix + a ``{"code": ...}`` payload recoverable via
    :func:`extract_connector_error_payload`. The consumer-facing message names
    the MCP entry by its configured title; the raw disconnect text is never the
    message (it is logged at the dispatch seam).
    """
    message = (
        f"the upstream MCP {config.title!r} connection was lost and reconnection "
        "failed; the tool call could not be completed"
    )
    payload = {"code": _UPSTREAM_MCP_UNAVAILABLE_CODE, "message": message, "error_kind": ErrorKind.UNAVAILABLE}
    text = f"{_error_prefix()}{json.dumps(payload)}"
    return mcp.types.CallToolResult(isError=True, content=[mcp.types.TextContent(type="text", text=text)])


def mcp_dispatch_failed_result(config: TaiMCPConfig, tool_name: str, kind: ErrorKind) -> mcp.types.CallToolResult:
    """Build an error ``CallToolResult`` for a reachable upstream whose tool call did not yield a usable result.

    Covers a protocol error / timeout (``McpError``) and a response that violated the tool's
    own advertised output schema (the calling SDK's validation ``RuntimeError``) — the upstream
    answered (or was reached) but the call failed, which is distinct from an unreachable pooled
    session (:func:`upstream_mcp_unavailable_result`) and from an auth block
    (:func:`managed_auth_error_result`).

    Mirrors their envelope — the connector-error prefix + a ``{"code": ...}`` payload recoverable
    via :func:`extract_connector_error_payload`. The consumer-facing message names the tool and
    the MCP entry by its configured title; the raw exception text (SDK/schema-validator internals)
    is NEVER the message — it is logged at the dispatch seam and kept in the health store's
    last_error, both operator surfaces. ``kind`` is the dispatch failure's (:class:`McpDispatchError`).
    """
    message = (
        f"the tool {tool_name!r} on MCP {config.title!r} could not be completed: the upstream "
        "server returned an error or an invalid response"
    )
    payload = {"code": _MCP_DISPATCH_FAILED_CODE, "message": message, "error_kind": kind}
    text = f"{_error_prefix()}{json.dumps(payload)}"
    return mcp.types.CallToolResult(isError=True, content=[mcp.types.TextContent(type="text", text=text)])


# Manifest MCP transports with a token-injection path: a Bearer header for http,
# JSON-RPC ``_meta`` for stdio.
_MANAGED_TRANSPORTS = frozenset({"stdio", "http"})


def check_managed_transport(config: TaiMCPConfig, transport: str) -> None:
    """Allow managed entries only on transports with a token-injection path."""
    if config.is_managed and transport not in _MANAGED_TRANSPORTS:
        raise RuntimeError(
            f"managed transport {transport!r} is not supported; connector-"
            "managed entries must be http (header auth) or stdio (_meta auth)."
        )


def prepare_managed_request(
    config: TaiMCPConfig,
    auth: ManagedAuth | None,
    transport: str,
) -> tuple[TaiMCPConfig, dict | None]:
    """Return ``(effective_config, meta)`` for one dispatch.

    ``auth is None`` → inject nothing: a non-managed entry. ``auth.access_token`` set →
    OAuth: stdio ``_meta`` token / http Bearer header. ``auth`` with no token → a form
    connection: merge its headers (http) or env (stdio).
    """
    if auth is None:
        return config, None
    if auth.access_token is not None:
        # OAuth managed entry.
        if transport == "stdio":
            return config, {_meta_token_key(): auth.access_token}
        # transport == "http" — unsupported transports rejected by the pre-flight.
        return _merge_http_auth(config, auth), None
    # A form connection — transport-matched (env for stdio, headers for http); the
    # connector's field targets match its sub-services' channel.
    if transport == "stdio":
        return _merge_stdio_env(config, auth.env), None
    return _merge_http_headers(config, auth.headers), None


def is_token_expired(payload: dict | None) -> bool:
    """True if a structured-error payload carries the token_expired code."""
    return payload is not None and payload.get("code") == _TOKEN_EXPIRED_CODE


# -- The seam: every managed request is prepared and its auth failure handled here --

# An RFC 6749 scope token (section 3.3 ``scope-token``).
_SCOPE_TOKEN_RE = re.compile(r"^[\x21\x23-\x5b\x5d-\x7e]+$")


class _TokenExpired:
    """A request's outcome meaning the access token it carried has expired (a 401, or the marker)."""

    def __init__(self, cause: BaseException | None) -> None:
        self.cause = cause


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
    ref = _require_managed(config)
    return ConnectorInsufficientScopeError(
        connection_id=auth.connection_id, connector_id=ref.connector_id, sub_service=ref.sub_service, scopes=scopes
    )


async def _close_session(mcp_client: FastMCPClient, dump: dict, ended_by: BaseException | None, what: str) -> None:
    """Close the pooled session keyed by ``dump``; a failing close is logged and never replaces the outcome.

    Closing a session that an HTTP refusal ended re-raises that refusal: it is logged at INFO, any
    other close failure at WARNING.
    """
    try:
        await mcp_client.close(config=dump)
    except Exception as exc:
        if exc is ended_by:
            logger.info("closed the pooled MCP session %s; it had ended with HTTP %s", what, mcp_http_status(exc))
        else:
            logger.warning("failed to close the pooled MCP session %s", what, exc_info=True)


async def _on_scope_challenge(
    config: TaiMCPConfig,
    auth: ManagedAuth,
    dump: dict,
    mcp_client: FastMCPClient,
    scopes: list[str],
    exc: BaseException,
) -> NoReturn:
    """A call's scope challenge: end its session, note the scopes for the next reconnect, raise the outcome.

    No refresh and no second request (a refresh cannot widen a grant). A store error while noting is
    logged at ERROR and does not change the call's answer.
    """
    await _close_session(mcp_client, dump, exc, f"of {config.title!r} that carried a scope challenge")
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


async def _call_once(
    config: TaiMCPConfig,
    auth: ManagedAuth | None,
    transport: str,
    mcp_client: FastMCPClient,
    run: Callable[[Any, dict | None], Awaitable[mcp.types.CallToolResult]],
    tool_name: str,
) -> mcp.types.CallToolResult | _TokenExpired:
    """One request of a call, its outcome classified before any error-kind reading.

    A 401 in the failure's chain, or the ``token_expired`` marker in the result, of a request that
    carried a managed access token is "token expired" — also when the client wrapped the 401 as a
    connect failure. A 403 scope challenge raises :class:`ConnectorInsufficientScopeError`. A lost or
    unbuildable session raises :class:`ClientDisconnectedError` (the one-shot reconnect handles it);
    any other failure of the remote call — a protocol error / timeout (``McpError``) or a response that
    violated the tool's advertised output schema (the calling SDK's validation ``RuntimeError``) — is
    wrapped as :class:`McpDispatchError`.
    """
    effective, meta = prepare_managed_request(config, auth, transport)
    dump = effective.model_dump()
    token = _sent_token(config, auth)
    try:
        async with mcp_client.current(config=dump) as client:
            result = await run(client, meta)
    except Exception as exc:
        if token is not None:
            if mcp_http_status(exc) == 401:
                return _TokenExpired(exc)
            scopes = _scope_challenge(exc)
            if scopes is not None and auth is not None:
                await _on_scope_challenge(config, auth, dump, mcp_client, scopes, exc)
        if isinstance(exc, ClientDisconnectedError):
            raise
        if isinstance(exc, (McpError, RuntimeError)):
            timed_out = isinstance(exc, McpError) and exc.error.code == httpx.codes.REQUEST_TIMEOUT
            kind = ErrorKind.TIMED_OUT if timed_out else ErrorKind.UPSTREAM_ERROR
            raise McpDispatchError(config.title, tool_name, kind) from exc
        raise
    if token is not None and is_token_expired(extract_connector_error_payload(result)):
        return _TokenExpired(None)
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
    """Run one tool call of ``config`` with its managed credential: the only place a call is prepared.

    ``run(client, meta)`` is the request on the pooled session. The entry is checked against its
    connector's server first, then the credential is resolved and merged (:func:`prepare_managed_request`).
    "Token expired" (:func:`_call_once`) force-refreshes fenced on the failing token, runs ONCE more with
    the fresh credential, then evicts the superseded pooled session when its key differs; a second
    "token expired" raises :class:`ConnectorAuthExpiredError`. A 401 for a non-managed or form entry is
    not touched, and a 403 is never treated as expiry. ``connection`` is the one the call names.
    """
    require_own_server(config)
    auth = await _resolve_for_config(config, connection=connection)
    outcome = await _call_once(config, auth, transport, mcp_client, run, tool_name)
    if not isinstance(outcome, _TokenExpired):
        return outcome
    managed = _require_managed(config)
    assert auth is not None  # noqa: S101 a token expiry is read only of a request that carried a token
    logger.info(
        "connectors: token expired from %s/%s (connection_id=%s) — force-refreshing and retrying once",
        managed.connector_id,
        managed.sub_service,
        auth.connection_id,
    )
    refreshed = await _force_refresh(config, auth, _sent_token(config, auth))
    retried: mcp.types.CallToolResult | _TokenExpired | None = None
    try:
        retried = await _call_once(config, refreshed, transport, mcp_client, run, tool_name)
        if isinstance(retried, _TokenExpired):
            raise ConnectorAuthExpiredError(
                connection_id=auth.connection_id,
                connector_id=managed.connector_id,
                sub_service=managed.sub_service,
            ) from retried.cause
        return retried
    finally:
        # The fresh session served the retry, so the superseded one is evicted whatever the retry's
        # outcome — but only by a genuinely distinct key (a rotated http header): on stdio the token
        # travels in ``_meta``, the key is unchanged, and closing it would evict the live session.
        superseded = prepare_managed_request(config, auth, transport)[0].model_dump()
        if superseded != prepare_managed_request(config, refreshed, transport)[0].model_dump():
            await _close_session(mcp_client, superseded, outcome.cause, "superseded by a token rotation")


async def call_with_auth(
    config: TaiMCPConfig,
    transport: str,
    tool_name: str,
    arguments: Any,
    mcp_client: FastMCPClient,
    *,
    connection: str | None = None,
) -> mcp.types.CallToolResult:
    """One MCP tool call through :func:`with_managed_auth`, under the settings-backed call-time budget.

    ``connection`` is the one the call names, of a ``many`` connector.
    """

    async def _call(client: Any, meta: dict | None) -> mcp.types.CallToolResult:
        return await client.call_tool_mcp(
            tool_name,
            arguments,
            meta=meta,
            timeout=mcp_dispatch_settings().call_timeout_seconds,
        )

    return await with_managed_auth(config, transport, mcp_client, _call, tool_name=tool_name, connection=connection)


async def evict_pooled_sessions(config: TaiMCPConfig, mcp_client: FastMCPClient) -> None:
    """Close every pooled MCP session of the entry ``config`` names, whoever's credential keyed it.

    A managed entry serves every principal with their own credential, so the pool holds one session
    per caller; each is the entry's by its title. A probe passes on a throwaway off-pool client, so a
    dead pooled session survives it; closing them forces each caller's next dispatch to build a
    fresh one. Nothing is resolved. A failed close raises once every session of the entry is dropped
    and its close attempted; the reload op reports it.
    """
    await mcp_client.close_where(lambda identity: identity.get("config", {}).get("title") == config.title)
