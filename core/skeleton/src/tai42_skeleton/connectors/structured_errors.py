"""The structured error of a connector's call: its codes, its framing, its reading, and the results built of it.

A structured error is a JSON ``{"code": ...}`` payload after the connector error prefix, in the text of
an error result. The connector-launched servers answer with one, and so does the adapter for a call it
could not complete. The anchored framing regex (anti-forgery) is load-bearing.
"""

from __future__ import annotations

import json
import re
from typing import Any

import mcp
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.manifest import TaiMCPConfig

from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorAuthExpiredError,
    ConnectorConnectionError,
    ConnectorErroredError,
    ConnectorInsufficientScopeError,
    ConnectorReconnectRequiredError,
    ConnectorRefreshFailingError,
)
from tai42_skeleton.connectors.settings import connector_adapter_settings

_TOKEN_EXPIRED_CODE = "token_expired"  # noqa: S105 - the error code a server sends, no credential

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


# The error prefix is the cross-repo wire contract with the connector-launched
# servers. It is read from settings lazily (never at import), so a ``.env``
# override applied by the CLI bootstrap and a changed setting take effect at the
# next call.
def _error_prefix() -> str:
    return connector_adapter_settings().error_prefix


def _framed_error(text: str) -> re.Match[str] | None:
    """The error sentinel framing ``text``, under the prefix as it is set now.

    Match the error prefix only at start-of-text or right after fastmcp's
    ``Error calling tool '<name>': `` framing — so a managed tool echoing user
    input can't forge the sentinel and trigger a phantom refresh.
    """
    return re.match(rf"(?:Error calling tool '[^']+': )?{re.escape(_error_prefix())}", text)


def __getattr__(name: str) -> object:
    # Expose the settings-backed prefix as a module attribute for importers
    # (``from structured_errors import CONNECTOR_ERROR_PREFIX``) while deferring the
    # settings read to each access (after the CLI env bootstrap)
    # rather than running it at import.
    if name == "CONNECTOR_ERROR_PREFIX":
        return _error_prefix()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def connector_error_payload(text: str) -> dict | None:
    """The connector structured-error payload an error's ``text`` frames, or ``None``.

    Only the anchored framing is trusted, so an echoed-back prefix in a tool's error string can't
    forge a match.
    """
    m = _framed_error(text)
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


def _connector_error_result(payload: dict[str, Any]) -> mcp.types.CallToolResult:
    """The error result framing ``payload``, which :func:`extract_connector_error_payload` recovers."""
    text = f"{_error_prefix()}{json.dumps(payload)}"
    return mcp.types.CallToolResult(isError=True, content=[mcp.types.TextContent(type="text", text=text)])


def managed_auth_error_result(
    exc: ConnectorConnectionError
    | ConnectorAuthExpiredError
    | ConnectorInsufficientScopeError
    | ConnectionRefusedByResolverError,
) -> mcp.types.CallToolResult:
    """Build an error ``CallToolResult`` for a managed tool call blocked on user action.

    Covers the resolver's refusal (no connection, a refusing state, a sub-service not enabled),
    a refresh refused for good (``revoked`` or ``error``: reconnect), refresh budget exhausted, a
    sign-in that had expired, an entry refused its credential, and a server's scope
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
        return _connector_error_result(payload)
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
    return _connector_error_result(payload)


def upstream_mcp_unavailable_result(config: TaiMCPConfig) -> mcp.types.CallToolResult:
    """Build an error ``CallToolResult`` for an upstream MCP whose connection was lost or could not be made.

    Mirrors :func:`managed_auth_error_result`'s envelope — the connector-error
    prefix + a ``{"code": ...}`` payload recoverable via
    :func:`extract_connector_error_payload`. The consumer-facing message names
    the MCP entry by its configured title; the raw disconnect text is never the
    message (it is logged at the dispatch seam).
    """
    message = (
        f"the connection to the upstream MCP {config.title!r} was lost or could not be made; "
        "the tool call could not be completed"
    )
    payload = {"code": _UPSTREAM_MCP_UNAVAILABLE_CODE, "message": message, "error_kind": ErrorKind.UNAVAILABLE}
    return _connector_error_result(payload)


def mcp_dispatch_failed_result(config: TaiMCPConfig, tool_name: str, kind: ErrorKind) -> mcp.types.CallToolResult:
    """Build an error ``CallToolResult`` for a reachable upstream whose tool call did not yield a usable result.

    Covers every :class:`~tai42_skeleton.connectors.token_injection.McpDispatchError` — the
    upstream answered (or was reached) but the call failed, which is distinct from a lost or unbuildable session
    (:func:`upstream_mcp_unavailable_result`) and from an auth block
    (:func:`managed_auth_error_result`).

    Mirrors their envelope — the connector-error prefix + a ``{"code": ...}`` payload recoverable
    via :func:`extract_connector_error_payload`. The consumer-facing message names the tool and
    the MCP entry by its configured title; the raw exception text (SDK/schema-validator internals)
    is NEVER the message — it is logged at the dispatch seam and kept in the health store's
    last_error, both operator surfaces. ``kind`` is the dispatch failure's.
    """
    message = (
        f"the tool {tool_name!r} on MCP {config.title!r} could not be completed: the upstream "
        "server returned an error or an invalid response"
    )
    payload = {"code": _MCP_DISPATCH_FAILED_CODE, "message": message, "error_kind": kind}
    return _connector_error_result(payload)


def is_token_expired(payload: dict | None) -> bool:
    """True if a structured-error payload carries the token_expired code."""
    return payload is not None and payload.get("code") == _TOKEN_EXPIRED_CODE
