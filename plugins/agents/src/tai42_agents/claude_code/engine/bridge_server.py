"""The MCP server the engine reaches the platform's tools by.

It lists the tools of the session's reach with their full definitions, and hands each call of one to the
platform as the act of the turn or of the open work whose agent made it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Final, cast
from uuid import uuid4

from claude_agent_sdk import HookContext, HookInput, HookMatcher, McpSdkServerConfig
from claude_agent_sdk.types import HookEvent, PreToolUseHookInput, SyncHookJSONOutput
from mcp import types
from mcp.server import Server

from .background_work import Binding
from .bridge_names import BRIDGE_SERVER_NAME, BRIDGE_TOOL_PREFIX, engine_tool_name
from .error_codes import ErrorCode
from .platform_waits import PlatformWaits
from .protocol import (
    ABSENT,
    CallFrame,
    CallResultFrame,
    DescribeFrame,
    DescribeResultFrame,
    EngineEvent,
    EventFrame,
    ReachTool,
)

#: Where the engine names, on a call's request, the model's tool use the call serves.
_TOOL_USE_ID: Final = "claudecode/toolUseId"


BridgeFrame = CallFrame | DescribeFrame | EventFrame


@dataclass(frozen=True, slots=True)
class _Announcement:
    """A call the engine is about to make: its agent, ``None`` the main thread, and the stops before it."""

    agent_id: str | None
    stops_before: int


class BridgeServer:
    """The server, over one engine life.

    ``send`` gives the frame its ``seq``, keeps it and writes it. ``turn_in_flight`` waits until a turn has
    its number, and ``work_of`` until what became of the newest start of the agent of the id it is given is known;
    it answers ``None`` for an agent whose newest run a refused turn started, whose call is refused.
    ``platform_waits`` stands the clock of a turn while a call of its own goes unanswered.
    """

    def __init__(
        self,
        *,
        send: Callable[[Callable[[int], BridgeFrame]], object],
        turn_in_flight: Callable[[], Awaitable[int]],
        work_of: Callable[[str], Awaitable[Binding | None]],
        platform_waits: PlatformWaits,
    ) -> None:
        """Serve an empty reach until the first ``start_in_turn``."""
        self._send = send
        self._turn_in_flight = turn_in_flight
        self._work_of = work_of
        self._platform_waits = platform_waits
        self._reach: list[ReachTool] = []
        # ``None`` is a tool the platform refused to describe.
        self._definitions: dict[str, types.Tool | None] = {}
        self._listing = asyncio.Lock()
        # Each tool use a hook announced and no call has taken.
        self._announced: dict[str, _Announcement] = {}
        self._stops = 0
        self._describes: dict[str, asyncio.Future[DescribeResultFrame]] = {}
        self._calls: dict[str, asyncio.Future[CallResultFrame]] = {}
        self._server: Server = Server(BRIDGE_SERVER_NAME)
        self._server.list_tools()(self._list_tools)
        # The platform checks a call's arguments where it runs the tool.
        self._server.call_tool(validate_input=False)(self._call_tool)

    # --- What the engine's options carry ----------------------------------------------------

    def mcp_servers(self) -> dict[str, McpSdkServerConfig]:
        """The server under the name the engine prefixes its tools with."""
        return {BRIDGE_SERVER_NAME: McpSdkServerConfig(type="sdk", name=BRIDGE_SERVER_NAME, instance=self._server)}

    def hook_matchers(self) -> dict[HookEvent, list[HookMatcher]]:
        """The hook that announces each call of this server's tools."""
        return {"PreToolUse": [HookMatcher(matcher=f"{BRIDGE_TOOL_PREFIX}.*", hooks=[self.announce_call])]}

    def platform_tool(self, engine_name: str) -> str | None:
        """The platform's name of the listed tool the engine calls ``engine_name``, ``None`` where it is none of them.

        Of the tools its spelling gives one name, the engine keeps the first listed.
        """
        listed = (tool.name for tool in self._reach if self._definitions.get(tool.name) is not None)
        return next((name for name in listed if engine_tool_name(name) == engine_name), None)

    # --- The subprocess's life --------------------------------------------------------------

    def start_in_turn(self, reach: Iterable[ReachTool]) -> None:
        """Serve a subprocess that starts inside a turn: the turn's reach, each tool described anew."""
        self._announced = {}
        self._reach = list(reach)
        self._definitions = {}
        # One ``describe`` of a name is in flight at a time, so one still unanswered serves this life too.
        self._describes = {name: answer for name, answer in self._describes.items() if not answer.done()}

    def restart_between_turns(self) -> None:
        """Serve a subprocess that starts outside a turn: the reach and the definitions already held."""
        self._announced = {}

    # --- A stop -----------------------------------------------------------------------------

    def stop_turn(self) -> None:
        """Let no call of the turn just stopped be sent under a later one.

        To be called once the engine has answered the interrupt, when every call it made before is announced.
        A call already sent ends by the platform's result, and an open work's call goes on.
        """
        # The SDK does not tell a server it did not build that the engine dropped a call, so the call's
        # handler still waits for its turn's number or its agent.
        self._stops += 1

    # --- The platform's answers -------------------------------------------------------------

    def take_describe_result(self, frame: DescribeResultFrame) -> None:
        """Hand a definition to the list that waits for it; one nothing waits for changes nothing."""
        answer = self._describes.get(frame.name)
        if answer is not None and not answer.done():
            answer.set_result(frame)

    def take_call_result(self, frame: CallResultFrame) -> None:
        """Hand a result to its call; one whose call ended with its subprocess changes nothing."""
        answer = self._calls.get(frame.call_id)
        if answer is not None and not answer.done():
            answer.set_result(frame)

    # --- The list ---------------------------------------------------------------------------

    async def _list_tools(self) -> list[types.Tool]:
        async with self._listing:
            reach, definitions = self._reach, self._definitions
            undescribed = [tool.name for tool in reach if tool.name not in definitions]
            if undescribed:
                await self._describe(undescribed, definitions)
        return [tool for tool in (definitions[entry.name] for entry in reach) if tool is not None]

    async def _describe(self, names: list[str], definitions: dict[str, types.Tool | None]) -> None:
        # A describe is a turn's act, and so is the error of one refused.
        turn = await self._turn_in_flight()
        answers = {name: self._describe_in_flight(name) for name in names}
        # ``wait`` leaves the answers pending where the subprocess ends, for the next one's list to take.
        await asyncio.wait(answers.values())
        for name, answer in answers.items():
            definition, error = answer.result().definition, answer.result().error
            if definition is not ABSENT:
                definitions[name] = types.Tool(
                    name=definition["name"], description=definition["description"], inputSchema=definition["schema"]
                )
            else:
                self._send_describe_failed(turn, str(error))
                definitions[name] = None
            self._describes.pop(name, None)

    def _describe_in_flight(self, name: str) -> asyncio.Future[DescribeResultFrame]:
        answer = self._describes.get(name)
        if answer is None:
            self._send(lambda seq: DescribeFrame(seq=seq, name=name))
            answer = self._describes[name] = asyncio.get_running_loop().create_future()
        return answer

    def _send_describe_failed(self, turn: int, message: str) -> None:
        event = EngineEvent(name="error", data={"code": ErrorCode.DESCRIBE_FAILED.value, "message": message})
        self._send(lambda seq: EventFrame(seq=seq, turn=turn, event=event))

    # --- A call -----------------------------------------------------------------------------

    async def announce_call(
        self,
        hook_input: HookInput,
        tool_use_id: str | None,  # noqa: ARG002 - the SDK's hook signature; the call's id stands in the input too
        context: HookContext,  # noqa: ARG002 - the SDK hands every hook its context; this one asks nothing of it
    ) -> SyncHookJSONOutput:
        """Keep the agent of a call the engine is about to make, and decide nothing of it.

        The engine waits for this answer before it makes the call, whose request names no agent.
        """
        announced = cast(PreToolUseHookInput, hook_input)
        self._announced[announced["tool_use_id"]] = _Announcement(announced.get("agent_id"), self._stops)
        return {}

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        meta = self._server.request_context.meta
        tool_use_id = (meta.model_extra or {}).get(_TOOL_USE_ID) if meta is not None else None
        if tool_use_id not in self._announced:
            return _tool_result(f"call {tool_use_id} was not announced by its PreToolUse hook", is_error=True)
        announcement = self._announced.pop(tool_use_id)
        if announcement.agent_id is None:
            turn, work_id = await self._turn_in_flight(), ABSENT
        else:
            binding = await self._work_of(announcement.agent_id)
            if binding is None:
                return _tool_result("bridge outside a turn names no open work", is_error=True)
            turn, work_id = binding.turn, binding.work_id
        if work_id is ABSENT and announcement.stops_before != self._stops:
            return _tool_result(f"call {tool_use_id} was stopped with its turn", is_error=True)

        call_id = str(uuid4())
        answer = self._calls[call_id] = asyncio.get_running_loop().create_future()
        try:
            self._send(
                lambda seq: CallFrame(
                    seq=seq, turn=turn, work_id=work_id, call_id=call_id, name=name, arguments=arguments
                )
            )
            result = await self._platform_waits.await_answer(answer, wait=call_id, turn=turn, work_id=work_id)
        finally:
            del self._calls[call_id]
        if result.error is not ABSENT:
            return _tool_result(result.error, is_error=True)
        return _tool_result(json.dumps(result.result, ensure_ascii=False), is_error=False)


def _tool_result(text: str, *, is_error: bool) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=is_error)
