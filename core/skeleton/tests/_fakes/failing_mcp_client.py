"""The kit's pooled MCP client over a session whose every remote call fails.

The lease is the real one, so a failure reaches the caller as the client classifies and stamps it.
"""

from __future__ import annotations

from typing import Any

from tai42_kit.clients.impl.mcp import FastMCPClient


def failing_mcp_client(failure: Exception) -> FastMCPClient:
    """A pooled client whose sessions raise ``failure`` for every ``call_tool_mcp``.

    The client's class carries ``failure``: the kit builds a client from its class alone to close one.
    """

    class _Session:
        @staticmethod
        async def call_tool_mcp(name: str, arguments: Any, meta: Any = None, timeout: Any = None) -> Any:
            raise failure

    class _FailingMcpClient(FastMCPClient):
        async def _create(self, **kwargs: Any) -> Any:
            return _Session()

        async def _close(self, client: Any) -> None:
            """Nothing to close: the session holds no connection."""

    return _FailingMcpClient()
