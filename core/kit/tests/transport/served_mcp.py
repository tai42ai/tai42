"""An ASGI app served in the test's own loop, on a unix socket or a loopback port."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator
from pathlib import Path

import uvicorn
from starlette.applications import Starlette

from tai42_kit.time_testing import poll_until


@contextlib.asynccontextmanager
async def served_on_a_socket(app: Starlette, path: Path) -> AsyncIterator[Path]:
    """``app`` served on the unix socket ``path`` until the block ends."""
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        async with _served(app, listener):
            yield path


@contextlib.asynccontextmanager
async def served_on_a_port(app: Starlette) -> AsyncIterator[str]:
    """``app`` served on a free loopback port until the block ends: its origin."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        async with _served(app, listener):
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"


@contextlib.asynccontextmanager
async def _served(app: Starlette, listener: socket.socket) -> AsyncIterator[None]:
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, timeout_graceful_shutdown=1))
    serving = asyncio.ensure_future(server.serve(sockets=[listener]))
    try:
        await poll_until(lambda: server.started or serving.done())
        yield
    finally:
        server.should_exit = True
        await serving
