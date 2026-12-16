"""A TCP connection opened for a caller that is cancelled as it opens is closed, never left to the garbage collector."""

import asyncio

import anyio
import pytest


async def test_a_connect_whose_caller_is_cancelled_as_its_connection_opens_closes_that_connection(monkeypatch):
    def accept(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    loop = asyncio.get_running_loop()
    caller = asyncio.current_task()
    assert caller is not None
    create_connection = loop.create_connection
    opened: list[asyncio.BaseTransport] = []

    async def open_then_cancel_the_caller(*args, **kwargs):
        transport, protocol = await create_connection(*args, **kwargs)
        opened.append(transport)
        caller.cancel()
        return transport, protocol

    monkeypatch.setattr(loop, "create_connection", open_then_cancel_the_caller)
    try:
        with pytest.raises(asyncio.CancelledError):
            await anyio.connect_tcp("127.0.0.1", port)
        caller.uncancel()
    finally:
        monkeypatch.undo()
        server.close()
        await server.wait_closed()
    assert [transport.is_closing() for transport in opened] == [True]
