"""SSE client transport for MCP over a Unix domain socket."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, override

from mcp import ClientSession
from mcp.client.sse import sse_client

from tai42_kit.transport.base_uds_transport import BaseUDSTransport


class SSEUDSTransport(BaseUDSTransport):
    """MCP client transport that speaks Server-Sent Events over a Unix domain socket."""

    @override
    @asynccontextmanager
    async def connect_session(self, **session_kwargs: Any) -> AsyncGenerator[ClientSession]:
        """Open an MCP client session over the socket's SSE endpoint."""
        client_cm = self._socket_client(sse_client, "/sse")
        async with self._run_session(client_cm, session_kwargs) as session:
            yield session
