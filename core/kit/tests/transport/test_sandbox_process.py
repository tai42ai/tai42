"""SandboxProcessTransport: MCP over a sandbox exec's streams, its process ended with the connection."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from fastmcp import Client
from mcp import ClientSession
from mcp.shared.exceptions import McpError
from mcp.types import (
    CONNECTION_CLOSED,
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ClientRequest,
    TextContent,
)
from pydantic import SecretStr
from tai42_contract.sandbox import (
    SandboxError,
    SandboxExecHandle,
    SandboxRefusedError,
    SandboxStreamChunk,
    SandboxStreamExit,
    SessionSandbox,
)
from tai42_contract.transport import Transport

from tai42_kit.process_testing import process_is_gone
from tai42_kit.sandbox import HostExecHandle, HostProcess
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until
from tai42_kit.transport import SandboxProcessTransport

_SERVER = str(Path(__file__).with_name("_line_mcp_server.py"))
_LOGGER = "tai42_kit.transport.sandbox_process"


class _HostSession:
    """The one verb the transport uses, its exec a process of this host."""

    async def exec_start(
        self, argv: Sequence[str], *, cwd: str | None, env: dict[str, SecretStr], timeout_seconds: float | None
    ) -> SandboxExecHandle:
        assert timeout_seconds is None
        given = {name: value.get_secret_value() for name, value in env.items()}
        process = await HostProcess.spawn(
            argv, cwd=cwd or os.getcwd(), env={"PATH": os.environ["PATH"], "PYTHONUTF8": "1", **given}, stdin=True
        )
        return HostExecHandle(process, deadline=None)


class _ScriptedExec(SandboxExecHandle):
    """An exec whose output is what the test puts in :attr:`items`; an exception among them is raised."""

    def __init__(self) -> None:
        self.items: asyncio.Queue[SandboxStreamChunk | SandboxStreamExit | Exception] = asyncio.Queue()
        self.kills = 0
        self.kill_may_end = asyncio.Event()
        self.kill_may_end.set()
        self.killed = False

    async def write_stdin(self, data: bytes) -> None:
        raise SandboxError("the exec takes no input")

    async def close_stdin(self) -> None:
        raise AssertionError("the transport ends its exec by a kill")

    @property
    def output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        return self._output()

    async def _output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        while True:
            item = await self.items.get()
            if isinstance(item, Exception):
                raise item
            yield item

    async def kill(self) -> None:
        self.kills += 1
        await park_until(self.kill_may_end)
        self.killed = True


class _ScriptedSession:
    def __init__(self, started: SandboxExecHandle | Exception) -> None:
        self._started = started

    async def exec_start(self, argv: Sequence[str], **_: Any) -> SandboxExecHandle:
        if isinstance(self._started, Exception):
            raise self._started
        return self._started


def _transport(session: object, *arguments: str, **options: Any) -> SandboxProcessTransport:
    return SandboxProcessTransport(
        cast(SessionSandbox, session), [sys.executable, _SERVER, *arguments], name="probe", **options
    )


async def _text(session: ClientSession, tool: str) -> str:
    result: CallToolResult = await session.send_request(_tool_request(tool), CallToolResult)
    content = result.content[0]
    assert isinstance(content, TextContent)
    return content.text


def _tool_request(tool: str) -> Any:
    return ClientRequest(CallToolRequest(params=CallToolRequestParams(name=tool)))


def _logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == _LOGGER]


def test_it_is_a_contract_transport() -> None:
    assert isinstance(_transport(_HostSession()), Transport)


async def test_calls_run_in_one_process_that_ends_with_the_connection(tmp_path: Path) -> None:
    transport = _transport(_HostSession(), env={"PROBE": SecretStr("alice")}, cwd=str(tmp_path))
    async with transport.connect_session() as session:
        await session.initialize()
        probe, cwd, pid = (await _text(session, "where")).split(" ")
        assert (probe, Path(cwd).resolve()) == ("alice", tmp_path.resolve())
        assert await _text(session, "large") == "é" * 1_000_000
        assert (await _text(session, "where")).endswith(f" {pid}")
    assert await process_is_gone(int(pid))


class _OwnSession(ClientSession):
    """A client session of the caller's own class."""


@pytest.mark.parametrize(
    ("options", "constructed"), [({}, ClientSession), ({"session_class": _OwnSession}, _OwnSession)]
)
async def test_the_session_is_of_the_class_given_and_the_library_s_where_none_is(
    options: dict[str, Any], constructed: type[ClientSession]
) -> None:
    async with _transport(_HostSession(), **options).connect_session() as session:
        assert type(session) is constructed
        await session.initialize()
        assert await _text(session, "large") == "é" * 1_000_000


async def test_a_fastmcp_client_calls_over_it_and_ends_the_process(tmp_path: Path) -> None:
    async with Client(_transport(_HostSession(), env={"PROBE": SecretStr("alice")}, cwd=str(tmp_path))) as client:
        called = await client.call_tool_mcp("where", {})
        assert isinstance(called.content[0], TextContent)
        pid = int(called.content[0].text.split(" ")[-1])
    assert await process_is_gone(pid)


async def test_each_stderr_line_is_logged_under_the_servers_name(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    async with _transport(_HostSession()).connect_session() as session:
        await session.initialize()
        await poll_until(lambda: "MCP server 'probe' stderr: ready" in _logged(caplog))
    assert _logged(caplog) == ["MCP server 'probe' stderr: ready"]


async def test_a_line_that_is_no_message_leaves_the_connection_up(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    async with _transport(_HostSession()).connect_session() as session:
        await session.initialize()
        assert await _text(session, "stray") == "stray"
    assert _logged(caplog) == ["MCP server 'probe' wrote a line of 13 bytes to its stdout that is no MCP message"]


async def test_a_server_that_exits_in_a_call_closes_the_connection(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    async with _transport(_HostSession()).connect_session() as session:
        await session.initialize()
        with pytest.raises(McpError) as in_flight:
            await _text(session, "die")
        assert in_flight.value.error.code == CONNECTION_CLOSED
        with pytest.raises(anyio.ClosedResourceError):
            await _text(session, "where")
    assert _logged(caplog)[1:] == [
        "MCP server 'probe' stderr: cannot go on",
        "MCP server 'probe' stderr: last words",
        "MCP server 'probe' exited with status 3",
    ]


async def test_a_server_that_exits_at_once_fails_the_handshake_and_logs_why(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    async with _transport(_HostSession(), "exit-at-once").connect_session() as session:
        with pytest.raises((McpError, anyio.ClosedResourceError)):
            await session.initialize()
    assert "MCP server 'probe' stderr: no such package" in _logged(caplog)
    assert _logged(caplog)[-1] == "MCP server 'probe' exited with status 1"


async def test_a_start_the_sandbox_refuses_raises_the_refusal() -> None:
    refusal = SandboxRefusedError("the session is asleep")
    with pytest.raises(SandboxRefusedError) as raised:
        async with _transport(_ScriptedSession(refusal)).connect_session():
            raise AssertionError("a refused start gives no session")
    assert raised.value is refusal


async def test_a_lost_exec_closes_the_connection(caplog: pytest.LogCaptureFixture) -> None:
    process = _ScriptedExec()
    async with _transport(_ScriptedSession(process)).connect_session() as session:
        request = asyncio.create_task(session.send_ping())
        await poll_until(lambda: any("takes no more messages" in line for line in _logged(caplog)))
        process.items.put_nowait(SandboxError("the session's compute is gone"))
        with pytest.raises(McpError) as in_flight:
            await asyncio.wait_for(request, WAIT_TIMEOUT_S)
    assert in_flight.value.error.code == CONNECTION_CLOSED
    assert _logged(caplog) == [
        "MCP server 'probe' takes no more messages: the exec takes no input",
        "MCP server 'probe' was lost: the session's compute is gone",
    ]
    assert process.killed


async def test_a_message_split_anywhere_arrives_whole() -> None:
    process = _ScriptedExec()
    arrived: list[object] = []

    async def collect(message: object) -> None:
        arrived.append(message)

    one = '{"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info","data":"é"}}\n'.encode()
    async with _transport(_ScriptedSession(process)).connect_session(message_handler=collect):
        for at in range(len(one)):
            process.items.put_nowait(SandboxStreamChunk(stream="stdout", data=one[at : at + 1]))
        process.items.put_nowait(SandboxStreamChunk(stream="stdout", data=one + one[:5]))
        process.items.put_nowait(SandboxStreamChunk(stream="stdout", data=one[5:]))
        await poll_until(lambda: len(arrived) == 3)
    assert [cast(Any, message).root.params.data for message in arrived] == ["é"] * 3


async def test_a_close_with_messages_still_arriving_is_clean() -> None:
    process = _ScriptedExec()
    handling = asyncio.Event()

    async def never_done(message: object) -> None:
        handling.set()
        await park_until(asyncio.Event())

    one = b'{"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info","data":"x"}}\n'
    process.items.put_nowait(SandboxStreamChunk(stream="stdout", data=one * 3))
    async with _transport(_ScriptedSession(process)).connect_session(message_handler=never_done):
        await asyncio.wait_for(handling.wait(), WAIT_TIMEOUT_S)
    assert process.killed


async def test_the_kill_ends_through_a_cancellation() -> None:
    process = _ScriptedExec()
    process.kill_may_end.clear()
    connected = asyncio.Event()

    async def hold() -> None:
        async with _transport(_ScriptedSession(process)).connect_session():
            connected.set()
            await park_until(asyncio.Event())

    holding = asyncio.create_task(hold())
    await asyncio.wait_for(connected.wait(), WAIT_TIMEOUT_S)
    holding.cancel()
    await poll_until(lambda: process.kills == 1)
    holding.cancel()
    await asyncio.sleep(0)
    assert not holding.done()
    process.kill_may_end.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(holding, WAIT_TIMEOUT_S)
    assert process.killed
