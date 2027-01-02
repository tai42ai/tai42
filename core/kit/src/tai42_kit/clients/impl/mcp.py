"""Pooled FastMCP client: connect over the configured transport and evict dead sessions."""

import asyncio
import logging
from typing import Literal, override

import anyio
import httpx
from fastmcp import Client
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED
from tai42_contract.errors import ClientConnectError
from tai42_contract.manifest import MCP_TRANSPORT_BY_ADDRESS, TaiMCPConfig

from tai42_kit.clients.background_end import end_in_background
from tai42_kit.clients.base import PooledClient, is_loop_bound_runtime_error, reject_unknown_connection_kwargs
from tai42_kit.clients.error_kinds import stamp_mcp_error_kind
from tai42_kit.clients.impl.mcp_lost_request import (
    DEAD_SESSION_ERROR_MARKERS,
    is_credential_refusal,
    is_session_terminated,
    request_was_not_run,
)
from tai42_kit.clients.settings import mcp_client_settings
from tai42_kit.transport import get_mcp_transport

logger = logging.getLogger(__name__)

# Connection kwargs a FastMCP client accepts. Anything else is rejected so it
# can't silently split the pool key.
_ALLOWED_KWARGS = frozenset({"config", "uds_protocol"})


class FastMCPClient(PooledClient[Client]):
    """A pooled ``fastmcp`` client keyed by connection ``config``, evicting dead sessions."""

    @override
    def _connect_seconds(self, **kwargs) -> float | None:
        return mcp_client_settings().connect_timeout_seconds

    def _connect_ran_out(self, seconds: float) -> ClientConnectError:
        return ClientConnectError(
            f"MCP client connect failed: connect/init did not complete within {seconds}s "
            "(MCP_CLIENT_CONNECT_TIMEOUT_SECONDS)"
        )

    def _per_scope(self, **kwargs) -> bool:
        # A launched server's connections are its own process's, and a unix socket is the same one under every scope.
        server = (kwargs.get("config") or {}).get("config") or {}
        return any(server.get(field) for field, transport in MCP_TRANSPORT_BY_ADDRESS.items() if transport == "http")

    async def _create(self, **kwargs) -> Client:
        if "config" not in kwargs:
            raise KeyError("FastMCP client requires a `config` kwarg")

        config = kwargs["config"]
        if not config or not isinstance(config, dict):
            raise TypeError("FastMCP client `config` must be a non-empty dict")
        reject_unknown_connection_kwargs("FastMCP client", kwargs, _ALLOWED_KWARGS)

        # The MCP wire protocol over a UDS socket; the caller (which owns the
        # runtime/CLI) supplies it. Ignored for non-UDS servers.
        uds_protocol: Literal["http", "sse"] = kwargs.get("uds_protocol", "http")
        tai_config = TaiMCPConfig(**config)
        # No ambient-header forwarding: fastmcp transports default
        # ``forward_incoming_headers=False``, so this server's own inbound headers
        # (incl. auth) are never leaked to the downstream MCP — only the headers
        # declared in ``config`` are sent. The conformance tests lock this so a
        # future fastmcp default-change fails loudly instead of leaking silently.
        #
        # Any build failure — the transport build (an invalid URL) or the fastmcp
        # connect (__aenter__ raises RuntimeError on a down upstream) — is wrapped
        # in ClientConnectError so the dispatch seam's unavailable-client handling
        # catches it; CancelledError is a BaseException and propagates untouched.
        try:
            transport = get_mcp_transport(tai_config, uds_protocol=uds_protocol)
            return await self._connect(Client(transport, name=tai_config.title))
        except Exception as exc:
            raise ClientConnectError(f"MCP client connect failed: {exc}") from exc

    async def _connect(self, client: Client) -> Client:
        """Enter ``client``; a connect that fails or whose caller is cancelled raises at once and is ended after.

        The wait never cancels the connect: fastmcp cuts the transport's close short on a cancelled one, and a
        stdio server that ignores SIGTERM would outlive it.
        """
        connect = asyncio.create_task(client.__aenter__())
        try:
            await asyncio.wait([connect])
            return connect.result()
        except BaseException:
            end_in_background(
                self._end_connect(client, connect), what=f"ending the connect to MCP server {client.name!r}"
            )
            raise

    async def _end_connect(self, client: Client, connect: asyncio.Task[Client]) -> None:
        """Close the transport, then end the connect task; a client that had connected after all is closed."""
        try:
            await client.transport.close()
        finally:
            connect.cancel()
            await asyncio.wait([connect])
            if not connect.cancelled() and connect.exception() is None:
                await self._close(client)

    async def _close(self, client: Client):
        """Leave the session; its transport, and a stdio server with it, is ended in the background."""
        connected = client.is_connected()
        try:
            await client.__aexit__(None, None, None)
        except Exception as exc:
            if connected:
                raise
            # fastmcp raises the error that ended the session again; its text can carry a URL's credential.
            logger.info("the session of MCP server %r had already ended (%s)", client.name, type(exc).__name__)
        finally:
            end_in_background(client.transport.close(), what=f"closing the transport of MCP server {client.name!r}")

    def _classify_error(self, exc: BaseException) -> None:
        stamp_mcp_error_kind(exc)

    def _request_was_not_run(self, exc: BaseException, *, alone: bool) -> bool:
        return request_was_not_run(exc, alone=alone)

    def _disconnection_exceptions(self) -> tuple[type[BaseException], ...]:
        return (*super()._disconnection_exceptions(), anyio.ClosedResourceError, anyio.BrokenResourceError)

    def _is_disconnection_error(self, exc: BaseException) -> bool:
        # anyio/asyncio surface a dead loop-bound transport as a plain
        # RuntimeError ("Event loop is closed" / "... attached to a different
        # loop"); match those by message so an unrelated RuntimeError raised by
        # caller code never tears down the pool.
        if super()._is_disconnection_error(exc) or is_loop_bound_runtime_error(exc):
            return True
        # A transport-level httpx failure means the connection is dead — except a
        # timeout, which means slow, not dead: evicting on it would churn the pool
        # into reconnects under load.
        if isinstance(exc, httpx.TransportError) and not isinstance(exc, httpx.TimeoutException):
            return True
        if is_credential_refusal(exc):
            return True
        # An MCP protocol error carrying the connection-closed code, or the stale
        # session-terminated shape after an upstream restart, is a dead session;
        # other codes (tool errors, request timeouts) are caller-visible and must
        # not evict.
        if isinstance(exc, McpError):
            if exc.error.code == CONNECTION_CLOSED:
                return True
            if is_session_terminated(exc):
                return True
        # fastmcp re-raises a collapsed session task as a plain RuntimeError with
        # one of these messages; match by substring like the loop-bound markers so
        # an unrelated caller RuntimeError never tears down the pool.
        return isinstance(exc, RuntimeError) and any(marker in str(exc) for marker in DEAD_SESSION_ERROR_MARKERS)
