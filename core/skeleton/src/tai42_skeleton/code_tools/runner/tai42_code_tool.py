# /// script
# requires-python = ">=3.13"
# dependencies = ["fastmcp"]
# ///
"""The module a code tool runs under and imports.

Run as ``python tai42_code_tool.py tool.py``, it serves the public functions of ``tool.py`` as MCP
tools over standard input and output. Imported by ``tool.py``, it offers what one call carries:

* ``connections["<connector_id>"]``: the owner's :class:`Connection` of that connector;
* ``variables["<name>"]``: the owner's value of that variable;
* ``call("<tool>", **arguments)``: a tool of the platform, run as the owner's key.

Each call runs in a child process forked from the loaded module, in a process group of its own. The
serving process stays single-threaded, so a fork copies no lock another thread holds.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import json
import os
import re
import signal
import socket
import sys
import threading
import traceback
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, NoReturn, cast

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult
from mcp import McpError
from mcp.server.lowlevel.server import request_ctx
from mcp.server.session import ServerSession
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, Request, RequestParams, Result

__all__ = ["Connection", "ToolError", "call", "connections", "variables"]

# A message is one line of JSON, however long.
_NO_LIMIT = sys.maxsize


@dataclass(frozen=True)
class Connection:
    """The owner's connection of one connector: its token, or its values by key where it has no token."""

    access_token: str | None = None
    fields: dict[str, str] = field(default_factory=dict)


#: The owner's connections by connector id. Filled in a call's own process alone.
connections: dict[str, Connection] = {}

#: The owner's values of variables by name. Filled in a call's own process alone.
variables: dict[str, str] = {}


def call(name: str, /, **arguments: Any) -> Any:
    """Run the platform's tool ``name`` as the owner's key and return its result.

    Blocks until the answer comes. Raises :class:`ToolError` with the platform's text where the call
    is refused or fails.
    """
    if _runner is None:
        raise ToolError(f"{name} was called outside a tool's call")
    return _runner.call(name, arguments)


class _Runner:
    """The serving process as a call's child reaches it, over the socket ``fd``.

    The child's whole group ends when the serving process does.
    """

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd
        self._received = open(fd, "rb", closefd=False)  # noqa: SIM115 - the call's process reads it until it ends
        self._sent = open(fd, "wb", closefd=False)  # noqa: SIM115 - the call's process writes to it until it ends
        self._sending = threading.Lock()
        self._numbers = itertools.count()
        self._waiting: dict[int, Future[Any]] = {}
        # The serving process reads the socket's end as this process's.
        os.register_at_fork(after_in_child=self._close)
        threading.Thread(target=self._receive, daemon=True).start()

    def _close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def send(self, message: dict[str, Any]) -> None:
        """Send ``message``; one JSON cannot hold raises before anything is sent."""
        line = json.dumps(message, ensure_ascii=False, allow_nan=False).encode() + b"\n"
        with self._sending:
            self._sent.write(line)
            self._sent.flush()

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        number = next(self._numbers)
        answer = self._waiting[number] = Future()
        self.send({"number": number, "name": name, "arguments": arguments})
        return answer.result()

    def _receive(self) -> None:
        for line in self._received:
            message = json.loads(line)
            answer = self._waiting.pop(message["number"])
            if "error" in message:
                answer.set_exception(ToolError(message["error"]))
            else:
                answer.set_result(message["value"])
        os.killpg(0, signal.SIGKILL)


_runner: _Runner | None = None


class _PlatformCallParams(RequestParams):
    name: str
    arguments: dict[str, Any]
    call: str


class _PlatformCall(Request[_PlatformCallParams, str]):
    method: str = "tai42/tools/call"
    params: _PlatformCallParams


class _PlatformAnswer(Result):
    value: Any = None


@dataclass(frozen=True)
class _Carried:
    """What one ``tools/call`` carries in ``_meta``, and the session it came on."""

    connections: dict[str, dict[str, Any]]
    variables: dict[str, str]
    call_id: str
    call_seconds: float
    session: ServerSession

    @classmethod
    def by_this_request(cls) -> _Carried:
        request = request_ctx.get()
        meta = request.meta.model_dump() if request.meta else {}
        return cls(
            connections=meta["tai42/connections"],
            variables=meta["tai42/variables"],
            call_id=meta["tai42/call"],
            call_seconds=float(meta["tai42/call_seconds"]),
            session=request.session,
        )

    async def platform_answer(self, asked: dict[str, Any]) -> dict[str, Any]:
        """The platform's answer to the call ``asked`` a child sent."""
        params = _PlatformCallParams(name=asked["name"], arguments=asked["arguments"], call=self.call_id)
        try:
            # The library types what a server may ask as a closed union.
            answer = await self.session.send_request(cast(Any, _PlatformCall(params=params)), _PlatformAnswer)
        except McpError as refused:
            return {"number": asked["number"], "error": refused.error.message}
        return {"number": asked["number"], "value": answer.value}


class _CodeTool(Tool):
    """One function of ``tool.py``, each call of it run in a child process."""

    function: Tool
    module_path: str
    result_max_bytes: int
    protocol: tuple[int, int]

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        carried = _Carried.by_this_request()
        pid, channel = _fork(lambda fd: self._run_in_child(fd, arguments, carried))
        try:
            async with asyncio.timeout(carried.call_seconds):
                ended = await self._until_ended(channel, carried)
        except TimeoutError:
            seconds = carried.call_seconds
            shown = int(seconds) if seconds.is_integer() else seconds
            raise ToolError(f"{self.name} did not finish within {shown} s and was ended") from None
        finally:
            channel.close()
            _end_group(pid)
        if ended is None:
            raise ToolError(f"{self.name} ended before it answered")
        if "error" in ended:
            raise ToolError(ended["error"])
        result = CallToolResult.model_validate_json(ended["result"])
        return ToolResult(result.content, result.structuredContent, result.meta, result.isError)

    async def _until_ended(self, channel: socket.socket, carried: _Carried) -> dict[str, Any] | None:
        """The message the child ended its call with, or ``None`` where it ended without one.

        The child's calls into the platform are answered meanwhile, side by side.
        """
        reader, writer = await asyncio.open_unix_connection(sock=channel, limit=_NO_LIMIT)

        async def answer(asked: dict[str, Any]) -> None:
            writer.write(json.dumps(await carried.platform_answer(asked)).encode() + b"\n")

        ended = None
        async with asyncio.TaskGroup() as answering:
            asked = []
            # A child that dies with an answer unread resets the socket.
            with contextlib.suppress(ConnectionResetError):
                while line := await reader.readline():
                    message = json.loads(line)
                    if "number" not in message:
                        ended = message
                        break
                    asked.append(answering.create_task(answer(message)))
            for task in asked:
                task.cancel()
        return ended

    def _run_in_child(self, fd: int, arguments: dict[str, Any], carried: _Carried) -> None:
        global _runner
        for stream in self.protocol:
            os.close(stream)
        runner = _runner = _Runner(fd)
        connections.update({connector: Connection(**given) for connector, given in carried.connections.items()})
        variables.update(carried.variables)
        asyncio.run(self._answer(runner, arguments))

    async def _answer(self, runner: _Runner, arguments: dict[str, Any]) -> None:
        """Run the function and send how it ended, whatever it left running."""
        try:
            message = {"result": self._bounded(await self.function.run(arguments))}
        except BaseException as raised:
            message = {"error": _failure(raised, self.module_path, in_call=True)}
        sys.stdout.flush()
        sys.stderr.flush()
        runner.send(message)
        os._exit(0)

    def _bounded(self, result: ToolResult) -> str:
        """The JSON of ``result``, refused where it is over the bound."""
        text = CallToolResult(
            content=result.content,
            structuredContent=result.structured_content,
            _meta=result.meta,
            isError=result.is_error,
        ).model_dump_json(by_alias=True, exclude_none=True)
        size, bound = len(text.encode()), self.result_max_bytes
        if size > bound:
            raise _RefusedError(f"the result is {size} bytes; the bound is {bound}")
        return text


def _fork(body: Callable[[int], None]) -> tuple[int, socket.socket]:
    """Run ``body`` in a child that leads a process group of its own.

    ``body`` is given its end of a socket; the child's pid and the socket's other end are returned.
    """
    ours, theirs = socket.socketpair()
    pid = os.fork()
    if pid == 0:
        # Held here, it would keep the child from reading the serving process's end.
        ours.close()
        _run_child(body, theirs)
    theirs.close()
    # Set on both sides, so the group stands whichever runs first; macOS finds no child that ended already.
    with contextlib.suppress(ProcessLookupError):
        os.setpgid(pid, pid)
    return pid, ours


def _run_child(body: Callable[[int], None], channel: socket.socket) -> NoReturn:
    try:
        os.setpgid(0, 0)
        body(channel.detach())
    except BaseException:
        traceback.print_exc()
    finally:
        os._exit(1)


def _end_group(pid: int) -> None:
    """End every process of the group the child ``pid`` leads, then reap the child."""
    # macOS refuses the signal where every process of the group has ended.
    with contextlib.suppress(PermissionError):
        os.killpg(pid, signal.SIGKILL)
    os.waitpid(pid, 0)


class _RefusedError(Exception):
    """What this program itself refuses; the text is the whole error."""


def _failure(raised: BaseException, module_path: str, *, in_call: bool) -> str:
    """``raised`` as its type and message, with the innermost line of the module it passed through."""
    if isinstance(raised, _RefusedError):
        return str(raised)
    message = str(raised)
    text = f"{type(raised).__name__}: {message}" if message else type(raised).__name__
    frames = [
        (frame.f_code.co_name, line)
        for frame, line in traceback.walk_tb(raised.__traceback__)
        if frame.f_code.co_filename == module_path
    ]
    if frames:
        function, line = frames[-1]
        where = f" in {function}" if in_call else ""
        text += f" ({os.path.basename(module_path)} line {line}{where})"
    # A lone surrogate, as an undecodable file name holds, has no UTF-8.
    return text.encode("utf-8", "replace").decode()


def _load(module_path: str) -> dict[str, Callable[..., Any]]:
    """Run the module and return the public functions it defines, by name, in their order."""
    module = ModuleType(Path(module_path).stem)
    module.__file__ = module_path
    sys.modules[module.__name__] = module
    # Compiled here and not imported, so no bytecode is written beside the file.
    code = compile(Path(module_path).read_bytes(), module_path, "exec", dont_inherit=True)
    exec(code, module.__dict__)  # noqa: S102 - running this file is what the program is for
    functions = {
        name: value
        for name, value in vars(module).items()
        if inspect.isfunction(value) and value.__module__ == module.__name__ and not name.startswith("_")
    }
    if not functions:
        raise _RefusedError(
            f"{os.path.basename(module_path)} defines no tool: "
            "a tool is a top-level function whose name does not start with _"
        )
    return functions


def _server(module_path: str, result_max_bytes: int, protocol: tuple[int, int]) -> FastMCP:
    server = FastMCP("code-tool")
    for name, function in _load(module_path).items():
        parsed = Tool.from_function(function, name=name)
        server.add_tool(
            _CodeTool(
                name=name,
                description=re.split(r"\n\s*\n", parsed.description)[0] if parsed.description else None,
                parameters=parsed.parameters,
                output_schema=parsed.output_schema,
                function=parsed,
                module_path=module_path,
                result_max_bytes=result_max_bytes,
                protocol=protocol,
            )
        )
    return server


class _Output:
    """The protocol's output as the library's stdio transport writes it."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self._writer = writer

    async def write(self, text: str) -> None:
        self._writer.write(text.encode())

    async def flush(self) -> None:
        await self._writer.drain()


async def _serve(server: FastMCP, protocol: tuple[int, int]) -> None:
    """Serve ``server`` on the ``protocol`` input and output until the input ends."""
    # The library's own streams read and write in threads.
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=_NO_LIMIT)
    source, sink = (open(fd, mode, 0) for fd, mode in zip(protocol, ("rb", "wb"), strict=True))  # noqa: SIM115 - the pipes' transports own and close them
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), source)
    transport, flow = await loop.connect_write_pipe(lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()), sink)
    output = _Output(asyncio.StreamWriter(transport, flow, None, loop))
    async with (
        server._lifespan_manager(),
        stdio_server(cast(Any, reader), cast(Any, output)) as (received, sent),
    ):
        await server._mcp_server.run(received, sent, server._mcp_server.create_initialization_options())


def _refuse(protocol: tuple[int, int], text: str) -> None:
    """Answer the client's first request with the error ``text``."""
    source, sink = protocol
    with open(source, "rb") as received, open(sink, "wb") as sent:
        if line := received.readline():
            error = {"code": -32000, "message": text}
            sent.write(json.dumps({"jsonrpc": "2.0", "id": json.loads(line)["id"], "error": error}).encode() + b"\n")


def _take_protocol() -> tuple[int, int]:
    """Take standard input and output for the protocol, away from the module and every process it starts.

    Standard input is empty from here on, and standard output is standard error.
    """
    protocol = os.dup(0), os.dup(1)
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    os.dup2(2, 1)
    cast(Any, sys.stdout).reconfigure(line_buffering=True)
    return protocol


def _on_the_path(module_directory: str, runner_directory: str) -> None:
    """Have the module and this file importable by name here and in every process the module starts."""
    sys.path[:1] = [module_directory, runner_directory]
    os.environ["PYTHONPATH"] = os.pathsep.join(
        filter(None, (module_directory, runner_directory, os.environ.get("PYTHONPATH")))
    )


def _main() -> None:
    # The module imports this file by its name and must find the state of the one that runs.
    sys.modules[Path(__file__).stem] = sys.modules[__name__]
    module_path = os.path.abspath(sys.argv[1])
    _on_the_path(os.path.dirname(module_path), os.path.dirname(os.path.abspath(__file__)))
    result_max_bytes = int(os.environ["TAI42_CODE_TOOL_RESULT_MAX_BYTES"])
    protocol = _take_protocol()
    try:
        server = _server(module_path, result_max_bytes, protocol)
    except BaseException as failed:
        _refuse(protocol, _failure(failed, module_path, in_call=False))
        sys.exit(1)
    # What stands unwritten here would be written again by every child.
    sys.stdout.flush()
    asyncio.run(_serve(server, protocol))


if __name__ == "__main__":
    _main()
