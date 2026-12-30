"""How long one MCP call may wait for connections to its server, however many requests it makes."""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from typing import Any

from tai42_contract.errors import ClientConnectError
from tai42_kit.clients.settings import mcp_client_settings


class ConnectWait:
    """How long one call has waited for connections to its server, over every request it makes.

    The client bounds one connect; the call's later ones have what is left of that bound.
    """

    def __init__(self) -> None:
        """Start with nothing waited."""
        self._waited = 0.0

    @property
    def spent(self) -> bool:
        """Whether nothing of the bound is left."""
        return self._waited >= mcp_client_settings().connect_timeout_seconds

    async def lease(self, held: AsyncExitStack, session: AbstractAsyncContextManager[Any]) -> Any:
        """Enter the pooled ``session`` into ``held`` within what is left; the client it leases.

        Raises :class:`ClientConnectError` where nothing is left before it connects.
        """
        seconds = mcp_client_settings().connect_timeout_seconds
        loop = asyncio.get_running_loop()
        started = loop.time()
        bound = asyncio.timeout(seconds - self._waited if self._waited else None)
        try:
            async with bound:
                return await held.enter_async_context(session)
        except TimeoutError as exc:
            if not bound.expired():
                raise
            raise ClientConnectError(
                f"MCP client connect failed: the call's connects did not complete within {seconds}s "
                "(MCP_CLIENT_CONNECT_TIMEOUT_SECONDS)"
            ) from exc
        finally:
            self._waited += loop.time() - started
