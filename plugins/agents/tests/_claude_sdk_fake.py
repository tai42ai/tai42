"""A ``ClaudeSDKClient`` whose Claude Code process is scripted.

The client, its control protocol, its message parser and its MCP bridge are the SDK's own; what is doubled is the
binary behind them. ``ScriptedClaude`` is that binary over every connect of a test: it keeps what the code under
test did, in order, answers the control requests as scripted, and writes the frames the test plays.

``ScriptedClaude().client`` stands where the code under test makes a ``ClaudeSDKClient`` of its options.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter, deque
from collections.abc import AsyncIterable, AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any, Final
from uuid import uuid4

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    CLIJSONDecodeError,
    Message,
    ProcessError,
    Transport,
)

from ._claude_sdk_frames import Frame, error_result

#: What the SDK raises for a line past its buffer.
UNREADABLE_LINE: Final = "Failed to decode JSON: JSON message exceeded maximum buffer size of 4096 bytes..."

#: The answer to ``get_settings`` of a process that runs on its settings document.
SETTINGS_TAKEN: Final[Mapping[str, Any]] = {"sources": [{"source": "flagSettings", "settings": {}}]}

#: How long ``ScriptedClaude.next`` waits for the code under test before the test fails.
PATIENCE_SECONDS: Final = 5.0


# --- What the code under test did -----------------------------------------------------------


@dataclass(frozen=True)
class Connected:
    """A ``connect()``, one that was refused as well."""

    options: ClaudeAgentOptions


@dataclass(frozen=True)
class Queried:
    """One message of a ``query()``, as it reached the process."""

    message: dict[str, Any]


@dataclass(frozen=True)
class Requested:
    """A control request, and how long its sender waits for the answer."""

    request: dict[str, Any]
    timeout_seconds: float


@dataclass(frozen=True)
class Disconnected:
    """A ``disconnect()`` of a connected client."""


Act = Connected | Queried | Requested | Disconnected


# --- How a control request is answered ------------------------------------------------------


@dataclass(frozen=True)
class _Success:
    response: dict[str, Any]


@dataclass(frozen=True)
class _Refusal:
    error: str


class _Held:
    """The request waits for the test's answer."""


class _Unanswered:
    """The request meets its sender's timeout, at once."""


class ScriptedClaude:
    """The Claude Code binary behind every client it makes."""

    def __init__(self) -> None:
        self.acts: list[Act] = []
        #: The conversation the process serves, stamped on each frame that names none.
        self.session_id = ""
        self._seen: Counter[type[Act]] = Counter()
        self._acted = asyncio.Event()
        self._refused_connects: deque[str | Exception] = deque()
        self._answers: dict[str, _Success | _Refusal | _Held | _Unanswered] = {
            "stop_task": _Success({}),
            "get_settings": _Success(dict(SETTINGS_TAKEN)),
        }
        self._waiting: dict[str, list[str]] = {}
        self._process: _ScriptedProcess | None = None
        # The process's own requests, by id, until the client answers.
        self._asked: dict[str, asyncio.Future[dict[str, Any]]] = {}

    def client(self, options: ClaudeAgentOptions) -> ClaudeSDKClient:
        return _Client(options, self)

    # --- Reading what the code under test did -----------------------------------------------

    async def next[A: Act](self, kind: type[A]) -> A:
        """The oldest act of ``kind`` this method has not returned yet, awaited where there is none."""
        try:
            async with asyncio.timeout(PATIENCE_SECONDS):
                while True:
                    acts = [act for act in self.acts if isinstance(act, kind)]
                    if len(acts) > self._seen[kind]:
                        self._seen[kind] += 1
                        return acts[self._seen[kind] - 1]
                    self._acted.clear()
                    await self._acted.wait()
        except TimeoutError:
            did = ", ".join(type(act).__name__ for act in self.acts) or "nothing"
            raise AssertionError(f"no further {kind.__name__} came; the code under test did: {did}") from None

    @property
    def requests(self) -> list[dict[str, Any]]:
        """Every control request sent, the connect's own handshake and its question about the settings aside."""
        return [act.request for act in self.acts if isinstance(act, Requested)]

    def note(self, act: Act) -> None:
        self.acts.append(act)
        self._acted.set()

    # --- Scripting the connect and the answers ----------------------------------------------

    def refuse_connect(self, reason: str | Exception) -> None:
        """Refuse the next connect.

        A text is the binary's own: it answers the start with an error result and exits, which the SDK raises as a
        ``ResultError``. An exception is the transport's, raised as it is.
        """
        self._refused_connects.append(reason)

    def answer(self, subtype: str, response: Mapping[str, Any]) -> None:
        """Answer every control request of ``subtype``, one that is held among them."""
        self._script(subtype, _Success(dict(response)))

    def refuse(self, subtype: str, error: str) -> None:
        """Answer every control request of ``subtype`` with an error, one that is held among them."""
        self._script(subtype, _Refusal(error))

    def hold(self, subtype: str) -> None:
        """Leave each control request of ``subtype`` waiting until ``answer`` or ``refuse``."""
        self._script(subtype, _Held())

    def never_answer(self, subtype: str) -> None:
        """Have the SDK give up on every control request of ``subtype``, without the wait its sender set."""
        self._script(subtype, _Unanswered())

    def _script(self, subtype: str, answer: _Success | _Refusal | _Held | _Unanswered) -> None:
        self._answers[subtype] = answer
        if isinstance(answer, _Success | _Refusal):
            for request_id in self._waiting.pop(subtype, []):
                self._respond(request_id, answer)

    def is_unanswered(self, subtype: str) -> bool:
        return isinstance(self._answers.get(subtype), _Unanswered)

    # --- What the process writes ------------------------------------------------------------

    def play(self, *frames: Frame) -> None:
        """Write frames on the connected process's stdout, in order."""
        process = self._connected()
        for frame in frames:
            process.put({"uuid": str(uuid4()), "session_id": self.session_id, **frame})

    def write_stderr(self, line: str) -> None:
        """Write a line on the connected process's stderr."""
        callback = self._connected().options.stderr
        if callback is not None:
            callback(line)

    def write_unreadable_line(self) -> None:
        """Write a line past the SDK's buffer: the SDK reads nothing more of the process, which runs on."""
        self._connected().put_error(unreadable_line())

    def die(self, exit_code: int = 1) -> None:
        """End the connected process under its client."""
        self._connected().end(exit_code)

    # --- What the process asks --------------------------------------------------------------

    async def ask_permission(
        self, tool_name: str, tool_input: Mapping[str, Any], *, tool_use_id: str, agent_id: str | None = None
    ) -> dict[str, Any]:
        """The permission callback's answer; cancelling the call withdraws the question."""
        request = {
            "subtype": "can_use_tool",
            "tool_name": tool_name,
            "display_name": tool_name,
            "input": dict(tool_input),
            "tool_use_id": tool_use_id,
        }
        return await self._ask(request | _agent(agent_id))

    async def list_tools(self, server: str) -> list[dict[str, Any]]:
        """The tools an in-process MCP server lists."""
        return (await self._ask_server(server, "tools/list", {}))["tools"]

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, Any],
        *,
        tool_use_id: str,
        agent_id: str | None = None,
        announced: bool = True,
    ) -> dict[str, Any]:
        """The result of an in-process MCP server's tool, its ``PreToolUse`` hooks run before where ``announced``."""
        if announced:
            await self._run_pre_tool_use_hooks(f"mcp__{server}__{tool}", arguments, tool_use_id, agent_id)
        meta = {"claudecode/toolUseId": tool_use_id}
        return await self._ask_server(server, "tools/call", {"name": tool, "arguments": dict(arguments), "_meta": meta})

    async def _run_pre_tool_use_hooks(
        self, tool_name: str, tool_input: Mapping[str, Any], tool_use_id: str, agent_id: str | None
    ) -> None:
        hook_input = {
            "session_id": self.session_id,
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_input": dict(tool_input),
            "tool_use_id": tool_use_id,
        }
        for registered in (self._connected().hooks or {}).get("PreToolUse", []):
            matcher = registered["matcher"]
            if matcher is None or re.fullmatch(matcher, tool_name):
                for callback_id in registered["hookCallbackIds"]:
                    request = {"subtype": "hook_callback", "callback_id": callback_id, "tool_use_id": tool_use_id}
                    await self._ask(request | {"input": hook_input | _agent(agent_id)})

    async def _ask_server(self, server: str, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        process = self._connected()
        if server not in process.mcp_sessions:
            client = {"name": "claude-code", "version": "2.1.330"}
            opening = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": client}
            await self._send_to_server(server, {"method": "initialize", "params": opening, "id": 0})
            await self._send_to_server(server, {"method": "notifications/initialized"})
            process.mcp_sessions[server] = 0
        process.mcp_sessions[server] += 1
        message = {"method": method, "params": dict(params), "id": process.mcp_sessions[server]}
        return await self._send_to_server(server, message)

    async def _send_to_server(self, server: str, message: dict[str, Any]) -> dict[str, Any]:
        request = {"subtype": "mcp_message", "server_name": server, "message": {"jsonrpc": "2.0", **message}}
        response = (await self._ask(request))["mcp_response"]
        if "error" in response:
            raise RuntimeError(response["error"]["message"])
        return response["result"]

    async def _ask(self, request: dict[str, Any]) -> dict[str, Any]:
        """The client's answer to a request of the process's; an error it answers is raised."""
        process = self._connected()
        request_id = str(uuid4())
        answer = self._asked[request_id] = asyncio.get_running_loop().create_future()
        process.put({"type": "control_request", "request_id": request_id, "request": request})
        try:
            response = await answer
        except asyncio.CancelledError:
            process.put({"type": "control_cancel_request", "request_id": request_id})
            raise
        finally:
            del self._asked[request_id]
        if response["subtype"] == "error":
            raise RuntimeError(response["error"])
        return response["response"]

    # --- The process's side of the stream ---------------------------------------------------

    def start(self, process: _ScriptedProcess) -> str | None:
        """Start a process: the text it refuses the start with, if it does."""
        refusal = self._refused_connects.popleft() if self._refused_connects else None
        if isinstance(refusal, Exception):
            raise refusal
        self._process = process
        self.session_id = process.options.resume or str(uuid4())
        return refusal

    def stop(self, process: _ScriptedProcess) -> None:
        """End what the process still asked and was asked."""
        if self._process is process:
            self._process = None
            self._waiting.clear()
            for answer in self._asked.values():
                if not answer.done():
                    answer.set_exception(ConnectionError("the Claude Code process ended before the answer"))

    def take_request(self, request_id: str, subtype: str) -> None:
        match self._answers.get(subtype):
            case _Success() | _Refusal() as answer:
                self._respond(request_id, answer)
            case _Held():
                self._waiting.setdefault(subtype, []).append(request_id)
            case _Unanswered():
                pass
            case None:
                raise AssertionError(f"the test scripts no answer to the control request {subtype}")

    def take_answer(self, response: dict[str, Any]) -> None:
        answer = self._asked.get(response["request_id"])
        if answer is not None and not answer.done():
            answer.set_result(response)

    def _respond(self, request_id: str, answer: _Success | _Refusal) -> None:
        if isinstance(answer, _Success):
            body = {"subtype": "success", "response": answer.response}
        else:
            body = {"subtype": "error", "error": answer.error}
        self._connected().put({"type": "control_response", "response": {"request_id": request_id, **body}})

    def _connected(self) -> _ScriptedProcess:
        if self._process is None:
            raise AssertionError("no Claude Code process is connected")
        return self._process


def _agent(agent_id: str | None) -> dict[str, Any]:
    return {} if agent_id is None else {"agent_id": agent_id}


def unreadable_line() -> CLIJSONDecodeError:
    return CLIJSONDecodeError("JSON message exceeded maximum buffer size of 4096 bytes", ValueError("too long"))


class _Client(ClaudeSDKClient):
    """The SDK's client over a scripted process, its calls noted."""

    def __init__(self, options: ClaudeAgentOptions, claude: ScriptedClaude) -> None:
        super().__init__(options, _ScriptedProcess(options, claude))
        self._claude = claude
        self._is_connected = False

    async def connect(self, prompt: str | AsyncIterable[dict[str, Any]] | None = None) -> None:
        self._claude.note(Connected(self.options))
        await super().connect(prompt)
        self._is_connected = True
        query: Any = self._query
        send = query._send_control_request

        async def noted_send(request: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
            if request["subtype"] != "get_settings":
                self._claude.note(Requested(request, timeout))
            return await send(request, 0 if self._claude.is_unanswered(request["subtype"]) else timeout)

        query._send_control_request = noted_send

    async def disconnect(self) -> None:
        if self._is_connected:
            self._claude.note(Disconnected())
            self._is_connected = False
        await super().disconnect()


class _ScriptedProcess(Transport):
    """One client's process: its stdin and its stdout, a connect at a time."""

    def __init__(self, options: ClaudeAgentOptions, claude: ScriptedClaude) -> None:
        self.options = options
        #: The hooks the connect registered, by event.
        self.hooks: dict[str, list[dict[str, Any]]] | None = None
        #: The id of the last request on each MCP session.
        self.mcp_sessions: dict[str, int] = {}
        self._claude = claude
        self._start_refusal: str | None = None
        self._exit_code: int | None = None
        self._stdout: asyncio.Queue[Frame | Exception | None] = asyncio.Queue()

    async def connect(self) -> None:
        self.hooks = None
        self.mcp_sessions = {}
        self._exit_code = None
        self._stdout = asyncio.Queue()
        self._start_refusal = self._claude.start(self)

    def put(self, frame: Frame) -> None:
        # A frame crosses as JSON, so a value that is none fails where it is played.
        self._stdout.put_nowait(json.loads(json.dumps(frame)))

    def put_error(self, error: Exception) -> None:
        """Have the SDK's reading of this process end with ``error``."""
        self._stdout.put_nowait(error)

    def end(self, exit_code: int) -> None:
        self._exit_code = exit_code
        message = f"Command failed with exit code {exit_code}"
        # An exit with 0 is the end of the output alone.
        error = ProcessError(message, exit_code, "Check stderr output for details") if exit_code else None
        self._stdout.put_nowait(error)
        self._claude.stop(self)

    async def write(self, data: str) -> None:
        if self._exit_code is not None:
            raise CLIConnectionError(f"Cannot write to terminated process (exit code: {self._exit_code})")
        message = json.loads(data)
        if message["type"] == "user":
            self._claude.note(Queried(message))
        elif message["type"] == "control_response":
            self._claude.take_answer(message["response"])
        elif message["request"]["subtype"] == "initialize":
            self._open(message["request_id"], message["request"])
        else:
            self._claude.take_request(message["request_id"], message["request"]["subtype"])

    def _open(self, request_id: str, request: dict[str, Any]) -> None:
        if self._start_refusal is None:
            self.hooks = request["hooks"]
            response = {"subtype": "success", "request_id": request_id, "response": {}}
            self.put({"type": "control_response", "response": response})
        else:
            self._claude.play(error_result(subtype="error_during_execution", errors=[self._start_refusal]))
            self.end(1)

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        while (item := await self._stdout.get()) is not None:
            if isinstance(item, Exception):
                raise item
            yield item

    async def close(self) -> None:
        self._claude.stop(self)

    def is_ready(self) -> bool:
        return self._exit_code is None

    async def end_input(self) -> None:
        """Nothing waits on the end of a scripted process's stdin."""


async def messages_of(*played: Frame) -> list[Message]:
    """What the SDK makes of frames, a message of each."""
    claude = ScriptedClaude()
    client = claude.client(ClaudeAgentOptions())
    await client.connect()
    claude.play(*played)
    read: list[Message] = []
    async for message in client.receive_messages():
        read.append(message)
        if len(read) == len(played):
            break
    await client.disconnect()
    return read
