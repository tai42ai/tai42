"""The code tools' runner as its own process, and the platform's end of its stream."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import shutil
import sys
import textwrap
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from tai42_kit.time_testing import poll_until

import tai42_skeleton

RUNNER = Path(tai42_skeleton.__file__).parent / "code_tools" / "runner" / "tai42_code_tool.py"

Platform = Callable[[dict[str, Any]], Awaitable[Any]]


class PlatformError(Exception):
    """Raised by a test's platform: the call is answered with this text as an error."""


async def _no_platform(params: dict[str, Any]) -> Any:
    raise AssertionError(f"the code called the platform: {params}")


class Runner:
    """One runner, spoken to in JSON-RPC as the platform speaks to it."""

    def __init__(self, process: asyncio.subprocess.Process, platform: Platform) -> None:
        self.process = process
        self.stderr = ""
        self.not_messages: list[bytes] = []
        self._platform = platform
        self._ids = itertools.count(1)
        self._waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._messages_read = asyncio.create_task(self._read_messages())
        self._stderr_read = asyncio.create_task(self._read_stderr())

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """The whole answer to ``method``, its ``result`` or its ``error``."""
        _, answer = self.start(method, params)
        return await answer

    def start(self, method: str, params: dict[str, Any] | None = None) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        """Send ``method``; its id, and the answer to come."""
        number = next(self._ids)
        answer = self._waiting[number] = asyncio.get_running_loop().create_future()
        self._send({"id": number, "method": method, "params": params or {}})
        return number, answer

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"method": method, "params": params or {}})

    async def initialize(self) -> dict[str, Any]:
        answer = await self.request(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        )
        if "result" in answer:
            self.notify("notifications/initialized")
        return answer

    async def tools(self) -> list[dict[str, Any]]:
        return (await self.request("tools/list"))["result"]["tools"]

    async def call(self, name: str, arguments: dict[str, Any] | None = None, **carried: Any) -> dict[str, Any]:
        """The result of one call of ``name``."""
        return (await self.request("tools/call", call_params(name, arguments, **carried)))["result"]

    async def error(self, name: str, arguments: dict[str, Any] | None = None, **carried: Any) -> str:
        """The error text one call of ``name`` fails with."""
        result = await self.call(name, arguments, **carried)
        assert result["isError"], result
        return result["content"][0]["text"]

    async def value(self, name: str, arguments: dict[str, Any] | None = None, **carried: Any) -> Any:
        """The wrapped value one call of ``name`` answers."""
        result = await self.call(name, arguments, **carried)
        assert not result["isError"], result
        return result["structuredContent"]["result"]

    async def close(self) -> None:
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()
        await self.exit_status()
        self._messages_read.cancel()
        # A process a call started may hold the runner's stderr after the runner has ended.
        await asyncio.gather(self._messages_read, self._stderr_read, return_exceptions=True)

    async def exit_status(self) -> int | None:
        """The status the runner ended with, once it has."""
        await poll_until(lambda: self.process.returncode is not None)
        return self.process.returncode

    def _send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    async def _read_messages(self) -> None:
        assert self.process.stdout is not None
        async with asyncio.TaskGroup() as answering:
            async for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    self.not_messages.append(line)
                    continue
                if "method" in message:
                    if "id" in message:
                        answering.create_task(self._answer(message))
                    continue
                self._waiting.pop(message["id"]).set_result(message)

    async def _answer(self, asked: dict[str, Any]) -> None:
        assert asked["method"] == "tai42/tools/call"
        try:
            answer: dict[str, Any] = {"result": {"value": await self._platform(asked["params"])}}
        except PlatformError as refused:
            answer = {"error": {"code": -32000, "message": str(refused)}}
        self._send({"id": asked["id"], **answer})

    async def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        async for line in self.process.stderr:
            self.stderr += line.decode()


def call_params(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    connections: dict[str, Any] | None = None,
    variables: dict[str, str] | None = None,
    call: str = "c" * 32,
    call_seconds: float = 60.0,
) -> dict[str, Any]:
    """The params of one ``tools/call``, with the ``_meta`` a call in the owner's session carries."""
    return {
        "name": name,
        "arguments": arguments or {},
        "_meta": {
            "tai42/connections": connections or {},
            "tai42/variables": variables or {},
            "tai42/call": call,
            "tai42/call_seconds": call_seconds,
        },
    }


@contextlib.asynccontextmanager
async def started(
    directory: Path,
    code: str,
    *,
    platform: Platform = _no_platform,
    result_max_bytes: int = 1 << 20,
    placed: bool = False,
) -> AsyncIterator[Runner]:
    """The runner over ``code`` in ``directory``, not yet initialized.

    With ``placed`` the two files lie in directories of their own beside it, as a pooled start keeps them.
    """
    runner_path, code_path = Path(RUNNER.name), Path("tool.py")
    if placed:
        runner_path = Path("..", f"{directory.name}.prepared-x", runner_path)
        code_path = Path("..", f"{directory.name}.files-x", code_path)
        for path in (runner_path, code_path):
            (directory / path).parent.mkdir()
    shutil.copy(RUNNER, directory / runner_path)
    (directory / code_path).write_text(textwrap.dedent(code))
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(runner_path),
        str(code_path),
        cwd=directory,
        env={
            "HOME": str(directory),
            "PATH": "/usr/bin:/bin",
            "TAI42_CODE_TOOL_RESULT_MAX_BYTES": str(result_max_bytes),
        },
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=1 << 26,
        start_new_session=True,
    )
    runner = Runner(process, platform)
    try:
        yield runner
    finally:
        await runner.close()


@contextlib.asynccontextmanager
async def serving(directory: Path, code: str, **given: Any) -> AsyncIterator[Runner]:
    """The runner over ``code``, initialized."""
    async with started(directory, code, **given) as runner:
        answer = await runner.initialize()
        assert "result" in answer, answer
        yield runner


async def load_failure(directory: Path, code: str, **given: Any) -> str:
    """The error the runner answers ``initialize`` with, having ended with status 1."""
    async with started(directory, code, **given) as runner:
        answer = await runner.initialize()
        assert await runner.exit_status() == 1
        return answer["error"]["message"]
