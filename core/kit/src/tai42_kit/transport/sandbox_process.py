"""The MCP client transport of a stdio server that runs as an exec inside a sandbox session.

The server speaks MCP over its standard streams: each message is one line of JSON, the client's on
its stdin and its own on its stdout. Each line of its stderr is logged under the server's name.

The exec has no deadline: it runs while the connection is open and is killed as the connection
closes. A server that ends first, by its own exit or with its session's compute, closes the
connection under the client: a request still waiting for its answer fails with the MCP error
``CONNECTION_CLOSED``, and a later one with anyio's ``ClosedResourceError``.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from typing import Any, override

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from fastmcp.client.transports import ClientTransport
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage
from pydantic import SecretStr, ValidationError
from tai42_contract.sandbox import SandboxError, SandboxExecHandle, SandboxStreamExit, SessionSandbox

from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

logger = logging.getLogger(__name__)


class SandboxProcessTransport(ClientTransport):
    """MCP client transport that starts a stdio server in a sandbox session, one process per connection."""

    def __init__(
        self,
        session: SessionSandbox,
        argv: Sequence[str],
        *,
        name: str,
        env: Mapping[str, SecretStr] | None = None,
        cwd: str | None = None,
        session_class: type[ClientSession] = ClientSession,
    ) -> None:
        """Describe the server: ``argv`` in ``session``, under ``env`` and ``cwd`` as the session's ``exec_start``.

        ``name`` is what the log calls the server; ``session_class`` is the client session constructed over
        its streams.
        """
        self._session = session
        self._argv = tuple(argv)
        self._name = name
        self._env = dict(env or {})
        self._cwd = cwd
        self._session_class = session_class

    @override
    @contextlib.asynccontextmanager
    async def connect_session(self, **session_kwargs: Any) -> AsyncGenerator[ClientSession]:
        """Start the server and yield the client session over it, not yet initialized; the exit kills the server.

        A start the sandbox refuses or fails raises its :class:`SandboxError`. The kill runs to its
        end through a cancellation of the caller.
        """
        process = await self._session.exec_start(self._argv, cwd=self._cwd, env=self._env, timeout_seconds=None)
        try:
            async with (
                _message_streams(process, self._name) as (read, write),
                self._session_class(read, write, **session_kwargs) as session,
            ):
                yield session
        finally:
            await finish_through_cancellation(process.kill(), what=f"the kill of MCP server {self._name!r}")


@contextlib.asynccontextmanager
async def _message_streams(
    process: SandboxExecHandle, name: str
) -> AsyncGenerator[
    tuple[MemoryObjectReceiveStream[SessionMessage | Exception], MemoryObjectSendStream[SessionMessage]]
]:
    """The messages ``process`` writes and those sent to it, both streams closed once its output ends."""
    received, read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write, sent = anyio.create_memory_object_stream[SessionMessage](0)

    async def carry() -> None:
        async with received, sent, anyio.create_task_group() as writing:
            writing.start_soon(_write_messages, process, sent, name)
            await _read_output(process, received, name)
            writing.cancel_scope.cancel()

    async with read, write, anyio.create_task_group() as carrying:
        carrying.start_soon(carry)
        try:
            yield read, write
        finally:
            carrying.cancel_scope.cancel()


async def _write_messages(
    process: SandboxExecHandle, sent: MemoryObjectReceiveStream[SessionMessage], name: str
) -> None:
    """Write each message to the server's stdin; a write the exec refuses ends the writing, and later sends fail."""
    async with sent:
        async for message in sent:
            line = message.message.model_dump_json(by_alias=True, exclude_none=True) + "\n"
            try:
                await process.write_stdin(line.encode())
            except SandboxError as error:
                logger.warning("MCP server %r takes no more messages: %s", name, error)
                return


async def _read_output(
    process: SandboxExecHandle, received: MemoryObjectSendStream[SessionMessage | Exception], name: str
) -> None:
    """Hand on each message of the server's stdout and log its stderr, until its output ends; the end is logged."""
    stdout, stderr = _Lines(), _Lines()
    try:
        async for item in process.output:
            if isinstance(item, SandboxStreamExit):
                ended = f"exited with status {item.exit_code}"
                break
            if item.stream == "stderr":
                for line in stderr.feed(item.data):
                    _log_stderr(name, line)
                continue
            for line in stdout.feed(item.data):
                await received.send(_parse_message(line, name))
        else:
            ended = "ended its output with no exit status"
    except SandboxError as error:
        ended = f"was lost: {error}"
    except anyio.BrokenResourceError:
        # The client closed the connection with a message of the server's still on its way to it.
        return
    if stderr.unfinished:
        _log_stderr(name, bytes(stderr.unfinished))
    logger.warning("MCP server %r %s", name, ended)


def _parse_message(line: bytes, name: str) -> SessionMessage | Exception:
    """The message ``line`` holds, or the error the client session is told of a line that holds none."""
    try:
        return SessionMessage(JSONRPCMessage.model_validate_json(line))
    except ValidationError as error:
        # The error's text quotes the line, which can carry what the server was entrusted with.
        logger.warning("MCP server %r wrote a line of %d bytes to its stdout that is no MCP message", name, len(line))
        return error


def _log_stderr(name: str, line: bytes) -> None:
    logger.info("MCP server %r stderr: %s", name, line.decode("utf-8", "replace"))


class _Lines:
    """Cuts a byte stream into its lines, however its chunks fall."""

    def __init__(self) -> None:
        self.unfinished = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        """Take the next chunk in; the lines it finished, without their line ends."""
        first, *rest = data.split(b"\n")
        self.unfinished += first
        if not rest:
            return []
        finished = [bytes(self.unfinished), *rest[:-1]]
        self.unfinished = bytearray(rest[-1])
        return finished
