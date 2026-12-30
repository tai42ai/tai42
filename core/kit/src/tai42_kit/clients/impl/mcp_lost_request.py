"""What the error a lost MCP session raises tells of the request it was lost on."""

import json
import traceback
from typing import Final

import anyio
import httpx
from fastmcp import Client
from mcp import ClientSession
from mcp.shared.exceptions import McpError
from mcp.shared.session import BaseSession

_NOT_CONNECTED: Final = "Client is not connected"

# fastmcp collapses a dead background session into a plain RuntimeError carrying
# one of these messages; matched by substring so an unrelated caller RuntimeError
# never evicts the pooled client.
DEAD_SESSION_ERROR_MARKERS: Final = (
    _NOT_CONNECTED,
    "Server session was closed unexpectedly",
    "Session task completed unexpectedly",
)

# The streamable-http MCP SDK answers a POST carrying a stale session id (the
# upstream restarted and dropped it) with HTTP 404 and surfaces it as an McpError
# of this exact shape. 32600 is the SDK's literal code (a positive quirk, not the
# negative JSON-RPC INVALID_REQUEST); paired with the message text so an unrelated
# error on a nearby code cannot false-evict the pooled client.
_SESSION_TERMINATED_CODE: Final = 32600
_SESSION_TERMINATED_MESSAGE: Final = "Session terminated"


def is_session_terminated(exc: McpError) -> bool:
    """Whether ``exc`` is the server's refusal of a request whose session it no longer holds."""
    return exc.error.code == _SESSION_TERMINATED_CODE and exc.error.message == _SESSION_TERMINATED_MESSAGE


def is_credential_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` is the server's HTTP 401 to a request, which ends the session the request was on."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == httpx.codes.UNAUTHORIZED


def request_was_not_run(exc: BaseException, *, alone: bool) -> bool:
    """Whether the tool call that lost its session with ``exc`` cannot have been run by the server.

    True where the session was gone before the call was sent, where the server refused the call as
    of a session it no longer holds, where it refused the call's credential, and where the call's
    connection could not be opened. The last two end the session for every request on it, so they
    count only when the lease was ``alone`` on the client. ``False`` for any other request: a tools
    listing, for one, can be the SDK's own check of a call already answered.
    """
    if isinstance(exc, httpx.ConnectError) or is_credential_refusal(exc):
        return alone and _refused_a_tool_call(exc)
    raised_through = {frame.f_code for frame, _ in traceback.walk_tb(exc.__traceback__)}
    if Client.call_tool_mcp.__code__ not in raised_through or ClientSession.list_tools.__code__ in raised_through:
        return False
    if isinstance(exc, McpError):
        return is_session_terminated(exc)
    if isinstance(exc, anyio.ClosedResourceError | anyio.BrokenResourceError):
        # Raised by the call's own send, the session's stream took nothing; raised by the session,
        # it can follow a call that went out.
        return BaseSession.send_request.__code__ in raised_through
    return isinstance(exc, RuntimeError) and _NOT_CONNECTED in str(exc)


def _refused_a_tool_call(exc: BaseException) -> bool:
    if not isinstance(exc, httpx.ConnectError | httpx.HTTPStatusError):
        return False
    try:
        message = json.loads(exc.request.content)
    except (RuntimeError, ValueError):
        # httpx raises RuntimeError for an error that carries no request or a body it did not keep:
        # neither is a message of the session, so nothing shows that a call was refused.
        return False
    return isinstance(message, dict) and message.get("method") == "tools/call"
