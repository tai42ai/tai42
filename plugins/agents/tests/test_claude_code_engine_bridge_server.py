"""The bridge server over the SDK's own in-process transport: the list, whose act each call is, and its answer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Hashable
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import UUID

import pytest
from claude_agent_sdk import ClaudeAgentOptions, HookContext, PreToolUseHookInput
from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

from tai42_agents.claude_code.engine.background_work import Binding
from tai42_agents.claude_code.engine.bridge_server import BridgeFrame, BridgeServer
from tai42_agents.claude_code.engine.platform_waits import PlatformWaits
from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    CallFrame,
    CallResultFrame,
    DescribeFrame,
    DescribeResultFrame,
    EngineEvent,
    EventFrame,
    ReachTool,
)

from ._waits import until

SCHEMA = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
STATUS = ReachTool(name="status", description="Read a status")
EVENTS = ReachTool(name="events", description="List the events")


class Daemon:
    """What the server is handed: the frames it sends, the turn in flight, and whose work an agent's act is."""

    def __init__(self) -> None:
        self.frames: list[BridgeFrame] = []
        self.refused: Exception | None = None
        #: What the stop of a turn's clock raises, and its going on.
        self.unstoppable: Exception | None = None
        self.stuck: Exception | None = None
        self.turn: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self.agents: dict[str, asyncio.Future[Binding | None]] = {}
        #: The wait each stopped clock stands for, with its turn, and those that ended.
        self.waits: list[tuple[Hashable, int]] = []
        self.answered: list[Hashable] = []
        self.server = BridgeServer(
            send=self._send,
            turn_in_flight=self._turn_in_flight,
            work_of=self._work_of,
            platform_waits=PlatformWaits(
                wait_on_platform=self._wait_on_platform, platform_answered=self._platform_answered
            ),
        )

    def _send(self, number: Callable[[int], BridgeFrame]) -> None:
        if self.refused is not None:
            raise self.refused
        self.frames.append(number(len(self.frames) + 1))

    def _wait_on_platform(self, wait: Hashable, *, turn: int) -> None:
        if self.unstoppable is not None:
            raise self.unstoppable
        self.waits.append((wait, turn))

    def _platform_answered(self, wait: Hashable) -> None:
        if self.stuck is not None:
            raise self.stuck
        self.answered.append(wait)

    async def _turn_in_flight(self) -> int:
        return await asyncio.shield(self.turn)

    async def _work_of(self, agent_id: str) -> Binding | None:
        return await asyncio.shield(self.agent(agent_id))

    def agent(self, agent_id: str) -> asyncio.Future[Binding | None]:
        return self.agents.setdefault(agent_id, asyncio.get_running_loop().create_future())

    async def sent(self, count: int) -> list[BridgeFrame]:
        await until(lambda: len(self.frames) >= count)
        return self.frames

    async def announce(self, tool_use_id: str, agent_id: str | None = None) -> object:
        hook_input: dict[str, Any] = {
            "session_id": "s",
            "transcript_path": "/t",
            "cwd": "/w",
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__tai42__status",
            "tool_input": {},
            "tool_use_id": tool_use_id,
        }
        if agent_id is not None:
            hook_input["agent_id"] = agent_id
        matcher = self.server.hook_matchers()["PreToolUse"][0]
        return await matcher.hooks[0](cast("PreToolUseHookInput", hook_input), tool_use_id, HookContext(signal=None))


class Engine:
    """The engine's side of one subprocess life: JSON-RPC requests, as the SDK hands them to the server."""

    def __init__(self, server: BridgeServer) -> None:
        self.bridge = SdkMcpBridge("tai42", server.mcp_servers()["tai42"]["instance"])
        self._last_id = 0

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._last_id += 1
        answer = await self.bridge.handle(
            {"jsonrpc": "2.0", "id": self._last_id, "method": method, "params": params},
        )
        assert answer is not None
        return answer

    async def tools(self) -> list[dict[str, Any]]:
        return (await self.request("tools/list", {}))["result"]["tools"]

    async def call(self, tool_use_id: str, name: str = "status", arguments: dict[str, Any] | None = None) -> Any:
        meta = {"progressToken": 2, "claudecode/toolUseId": tool_use_id}
        params = {"name": name, "arguments": arguments or {}, "_meta": meta}
        return (await self.request("tools/call", params))["result"]


@asynccontextmanager
async def connected(daemon: Daemon) -> AsyncIterator[Engine]:
    engine = Engine(daemon.server)
    client_info = {"name": "engine", "version": "1"}
    await engine.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client_info})
    await engine.bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    try:
        yield engine
    finally:
        await engine.bridge.aclose()


def described(tool: ReachTool) -> DescribeResultFrame:
    definition = {"name": tool.name, "description": tool.description, "schema": SCHEMA}
    return DescribeResultFrame(name=tool.name, definition=definition)


def listed(tool: ReachTool) -> dict[str, Any]:
    return {"name": tool.name, "description": tool.description, "inputSchema": SCHEMA}


def text_result(text: str, *, is_error: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


@asynccontextmanager
async def listing_done(daemon: Daemon) -> AsyncIterator[Engine]:
    """A subprocess that started in turn 3 and holds the one tool ``status``; the frames so far dropped."""
    daemon.turn.set_result(3)
    daemon.server.start_in_turn([STATUS])
    async with connected(daemon) as engine:
        tools = asyncio.create_task(engine.tools())
        await daemon.sent(1)
        daemon.server.take_describe_result(described(STATUS))
        assert await tools == [listed(STATUS)]
        daemon.frames.clear()
        yield engine


# --- What the options carry -----------------------------------------------------------------


def test_the_options_take_the_server_and_its_hook_on_its_own_tools_alone() -> None:
    async def run() -> None:
        server = Daemon().server
        options = ClaudeAgentOptions(mcp_servers={**server.mcp_servers()}, hooks=server.hook_matchers())
        assert isinstance(options.mcp_servers, dict)
        config = options.mcp_servers["tai42"]
        assert (config.get("type"), config.get("name")) == ("sdk", "tai42")
        assert options.hooks is not None
        assert [matcher.matcher for matcher in options.hooks["PreToolUse"]] == ["mcp__tai42__.*"]

    asyncio.run(run())


# --- The engine's names of the tools --------------------------------------------------------


def test_a_tool_is_known_by_the_engines_name_of_it_once_listed() -> None:
    async def run() -> None:
        daemon = Daemon()
        daemon.turn.set_result(3)
        dotted = ReachTool(name="srv__db.create", description="Create a row")
        daemon.server.start_in_turn([STATUS, dotted])
        async with connected(daemon) as engine:
            tools = asyncio.create_task(engine.tools())
            await daemon.sent(2)
            daemon.server.take_describe_result(described(STATUS))
            daemon.server.take_describe_result(described(dotted))
            await tools
            assert daemon.server.platform_tool("mcp__tai42__status") == "status"
            assert daemon.server.platform_tool("mcp__tai42__srv__db_create") == "srv__db.create"
            for other in ("status", "Bash", "mcp__other__status", "mcp__tai42__gone"):
                assert daemon.server.platform_tool(other) is None

    asyncio.run(run())


@pytest.mark.parametrize(("is_first_described", "name"), [(True, "db.create"), (False, "db_create")])
def test_of_two_tools_the_engine_gives_one_name_the_first_listed_has_it(is_first_described: bool, name: str) -> None:
    async def run() -> None:
        daemon = Daemon()
        daemon.turn.set_result(3)
        first, second = (ReachTool(name=name, description="Create a row") for name in ("db.create", "db_create"))
        daemon.server.start_in_turn([first, second])
        async with connected(daemon) as engine:
            tools = asyncio.create_task(engine.tools())
            await daemon.sent(2)
            refused = DescribeResultFrame(name=first.name, error="out of reach")
            daemon.server.take_describe_result(described(first) if is_first_described else refused)
            daemon.server.take_describe_result(described(second))
            await tools
            assert daemon.server.platform_tool("mcp__tai42__db_create") == name

    asyncio.run(run())


# --- The list -------------------------------------------------------------------------------


def test_the_list_describes_each_tool_of_the_reach_once_in_a_life() -> None:
    async def run() -> None:
        daemon = Daemon()
        daemon.turn.set_result(3)
        daemon.server.start_in_turn([STATUS, EVENTS])
        async with connected(daemon) as engine:
            first, second = asyncio.create_task(engine.tools()), asyncio.create_task(engine.tools())
            await daemon.sent(2)
            daemon.server.take_describe_result(described(EVENTS))
            daemon.server.take_describe_result(described(STATUS))
            assert await first == await second == await engine.tools() == [listed(STATUS), listed(EVENTS)]
        assert daemon.frames == [DescribeFrame(seq=1, name="status"), DescribeFrame(seq=2, name="events")]

    asyncio.run(run())


def test_a_tool_the_platform_refuses_to_describe_is_left_out_with_the_turns_error() -> None:
    async def run() -> None:
        daemon = Daemon()
        daemon.turn.set_result(3)
        daemon.server.start_in_turn([STATUS, EVENTS])
        async with connected(daemon) as engine:
            tools = asyncio.create_task(engine.tools())
            await daemon.sent(2)
            refusal = "tool events is not in the session's reach"
            daemon.server.take_describe_result(DescribeResultFrame(name="events", error=refusal))
            daemon.server.take_describe_result(described(STATUS))
            assert await tools == [listed(STATUS)]
            assert await engine.tools() == [listed(STATUS)]
        error = EngineEvent(name="error", data={"code": "describe_failed", "message": refusal})
        assert daemon.frames[2:] == [EventFrame(seq=3, turn=3, event=error)]

    asyncio.run(run())


def test_no_describe_is_sent_before_a_turn_is_in_flight() -> None:
    async def run() -> None:
        daemon = Daemon()
        daemon.server.start_in_turn([STATUS])
        async with connected(daemon) as engine:
            tools = asyncio.create_task(engine.tools())
            await asyncio.sleep(0.05)
            assert daemon.frames == []
            daemon.turn.set_result(3)
            assert await daemon.sent(1) == [DescribeFrame(seq=1, name="status")]
            daemon.server.take_describe_result(described(STATUS))
            assert await tools == [listed(STATUS)]

    asyncio.run(run())


def test_a_restart_between_turns_lists_from_what_is_held() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon):
            pass
        daemon.turn = asyncio.get_running_loop().create_future()
        daemon.server.restart_between_turns()
        async with connected(daemon) as engine:
            assert await engine.tools() == [listed(STATUS)]
        assert daemon.frames == []

    asyncio.run(run())


def test_a_start_in_a_turn_lists_the_new_reach_described_anew() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon):
            pass
        daemon.server.start_in_turn([EVENTS, STATUS])
        async with connected(daemon) as engine:
            tools = asyncio.create_task(engine.tools())
            assert await daemon.sent(2) == [DescribeFrame(seq=1, name="events"), DescribeFrame(seq=2, name="status")]
            daemon.server.take_describe_result(described(EVENTS))
            daemon.server.take_describe_result(described(STATUS))
            assert await tools == [listed(EVENTS), listed(STATUS)]

    asyncio.run(run())


def test_a_describe_a_dead_subprocess_left_unanswered_serves_the_next_and_is_not_sent_twice() -> None:
    async def run() -> None:
        daemon = Daemon()
        daemon.turn.set_result(3)
        daemon.server.start_in_turn([STATUS])
        async with connected(daemon) as engine:
            unanswered = asyncio.create_task(engine.tools())
            await daemon.sent(1)
        with pytest.raises(Exception, match="SDK MCP server 'tai42' session closed"):
            await unanswered
        daemon.server.start_in_turn([STATUS])
        async with connected(daemon) as engine:
            tools = asyncio.create_task(engine.tools())
            await asyncio.sleep(0.05)
            daemon.server.take_describe_result(described(STATUS))
            assert await tools == [listed(STATUS)]
        assert daemon.frames == [DescribeFrame(seq=1, name="status")]

    asyncio.run(run())


def test_a_describe_that_cannot_be_sent_fails_the_list_and_the_next_list_sends_it() -> None:
    async def run() -> None:
        daemon = Daemon()
        daemon.turn.set_result(3)
        daemon.server.start_in_turn([STATUS])
        async with connected(daemon) as engine:
            daemon.refused = RuntimeError("no room for the frame")
            answer = await engine.request("tools/list", {})
            assert answer["error"]["message"] == "no room for the frame"
            daemon.refused = None
            tools = asyncio.create_task(engine.tools())
            await daemon.sent(1)
            daemon.server.take_describe_result(described(STATUS))
            assert await tools == [listed(STATUS)]

    asyncio.run(run())


def test_a_definition_nothing_waits_for_changes_nothing() -> None:
    async def run() -> None:
        daemon = Daemon()
        daemon.server.take_describe_result(described(EVENTS))
        async with listing_done(daemon) as engine:
            daemon.server.take_describe_result(DescribeResultFrame(name="status", error="late"))
            assert await engine.tools() == [listed(STATUS)]

    asyncio.run(run())


# --- Whose act a call is --------------------------------------------------------------------


def test_the_hook_decides_nothing() -> None:
    async def run() -> None:
        assert await Daemon().announce("toolu_1", "agent-1") == {}

    asyncio.run(run())


def test_a_main_thread_call_is_the_turns() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1", arguments={"id": "a"}))
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            assert frame == CallFrame(seq=1, turn=3, call_id=frame.call_id, name="status", arguments={"id": "a"})
            assert UUID(frame.call_id).version == 4
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=True, result={"state": "שלום"}))
            assert await call == text_result('{"state": "שלום"}', is_error=False)

    asyncio.run(run())


def test_a_main_thread_call_waits_for_its_turns_number() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            daemon.turn = asyncio.get_running_loop().create_future()
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1"))
            await asyncio.sleep(0.05)
            assert daemon.frames == []
            daemon.turn.set_result(4)
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            assert (frame.turn, frame.work_id) == (4, ABSENT)
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=True, result=None))
            assert await call == text_result("null", is_error=False)

    asyncio.run(run())


@pytest.mark.parametrize(
    "bound", [Binding(turn=2, work_id="run-1"), Binding(turn=3)], ids=["an open work's", "the turn's"]
)
def test_an_agents_call_is_whose_its_work_is_once_the_agent_is_known(bound: Binding) -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            # No turn is in flight: an open work outlives the turn that started it.
            daemon.turn = asyncio.get_running_loop().create_future()
            await daemon.announce("toolu_1", "agent-1")
            call = asyncio.create_task(engine.call("toolu_1"))
            await asyncio.sleep(0.05)
            assert daemon.frames == []
            daemon.agent("agent-1").set_result(bound)
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            assert (frame.turn, frame.work_id) == (bound.turn, bound.work_id)
            assert daemon.waits == ([(frame.call_id, 3)] if bound.work_id is ABSENT else [])
            assert daemon.answered == []
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=True, result="done"))
            assert await call == text_result('"done"', is_error=False)
            assert daemon.answered == ([frame.call_id] if bound.work_id is ABSENT else [])

    asyncio.run(run())


def test_the_call_of_an_agent_of_a_refused_turn_is_refused_and_not_sent() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            daemon.agent("a1").set_result(None)
            await daemon.announce("t1", "a1")
            refusal = "bridge outside a turn names no open work"
            assert await engine.call("t1") == text_result(refusal, is_error=True)
            assert daemon.frames == []

    asyncio.run(run())


def test_calls_side_by_side_each_take_their_own_agent_and_result() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            daemon.agent("agent-1").set_result(Binding(turn=2, work_id="run-1"))
            await daemon.announce("toolu_1", "agent-1")
            await daemon.announce("toolu_2")
            second = asyncio.create_task(engine.call("toolu_2", arguments={"id": "a"}))
            await daemon.sent(1)
            first = asyncio.create_task(engine.call("toolu_1", arguments={"id": "a"}))
            frames = [frame for frame in await daemon.sent(2) if isinstance(frame, CallFrame)]
            assert [(frame.turn, frame.work_id) for frame in frames] == [(3, ABSENT), (2, "run-1")]
            assert frames[0].call_id != frames[1].call_id
            daemon.server.take_call_result(CallResultFrame(call_id=frames[1].call_id, ok=True, result=1))
            daemon.server.take_call_result(CallResultFrame(call_id=frames[0].call_id, ok=True, result=2))
            assert await first == text_result("1", is_error=False)
            assert await second == text_result("2", is_error=False)

    asyncio.run(run())


def test_a_call_no_hook_announced_is_refused_and_one_announcement_serves_one_call() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            refused = text_result("call toolu_1 was not announced by its PreToolUse hook", is_error=True)
            assert await engine.call("toolu_1") == refused
            assert daemon.frames == []
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1"))
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=True, result=1))
            await call
            assert await engine.call("toolu_1") == refused
            assert len(daemon.frames) == 1

    asyncio.run(run())


@pytest.mark.parametrize("start", ["start_in_turn", "restart_between_turns"])
def test_an_announcement_ends_with_its_subprocess(start: str) -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon):
            await daemon.announce("toolu_1")
        if start == "start_in_turn":
            daemon.server.start_in_turn([])
        else:
            daemon.server.restart_between_turns()
        async with connected(daemon) as engine:
            assert (await engine.call("toolu_1"))["isError"] is True
        assert daemon.frames == []

    asyncio.run(run())


# --- A call's end ---------------------------------------------------------------------------


def test_the_platforms_error_is_the_calls_error_result() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1"))
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            stopped = f"call {frame.call_id} was stopped"
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=False, error=stopped))
            assert await call == text_result(stopped, is_error=True)

    asyncio.run(run())


def test_the_arguments_reach_the_platform_unchecked() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1", arguments={"id": 7}))
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            assert frame.arguments == {"id": 7}
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=False, error="id is not a string"))
            assert await call == text_result("id is not a string", is_error=True)

    asyncio.run(run())


def test_a_call_whose_handed_callback_raises_is_an_error_result_with_its_text() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            await daemon.announce("toolu_1", "agent-1")
            daemon.agent("agent-1").set_exception(RuntimeError("no such agent"))
            assert await engine.call("toolu_1") == text_result("no such agent", is_error=True)

            await daemon.announce("toolu_2")
            daemon.refused = RuntimeError("no room for the frame")
            assert await engine.call("toolu_2") == text_result("no room for the frame", is_error=True)

            await daemon.announce("toolu_3")
            daemon.turn = asyncio.get_running_loop().create_future()
            daemon.turn.set_exception(RuntimeError("no turn"))
            assert await engine.call("toolu_3") == text_result("no turn", is_error=True)
        assert daemon.frames == []

    asyncio.run(run())


def test_a_call_whose_turns_clock_cannot_be_stopped_is_an_error_result_and_waits_for_no_answer() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            daemon.unstoppable = RuntimeError("no clock")
            await daemon.announce("toolu_1")
            assert await engine.call("toolu_1") == text_result("no clock", is_error=True)
            (frame,) = daemon.frames
            assert isinstance(frame, CallFrame)
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=True, result=1))
            assert daemon.answered == []

    asyncio.run(run())


def test_an_answered_call_whose_turns_clock_cannot_go_on_is_an_error_result() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            daemon.stuck = RuntimeError("no clock")
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1"))
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=True, result=1))
            assert await call == text_result("no clock", is_error=True)

    asyncio.run(run())


def test_a_call_that_cannot_be_sent_is_an_error_result_of_that_whatever_the_clock_does() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            daemon.refused = RuntimeError("no room for the frame")
            daemon.stuck = RuntimeError("no clock")
            await daemon.announce("toolu_1")
            assert await engine.call("toolu_1") == text_result("no room for the frame", is_error=True)
            assert daemon.waits == []

    asyncio.run(run())


def test_a_call_ends_with_its_subprocess_though_its_turns_clock_cannot_go_on() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            daemon.stuck = RuntimeError("no clock")
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1"))
            await daemon.sent(1)
        with pytest.raises(Exception, match="SDK MCP server 'tai42' session closed"):
            await call
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(run())


def test_a_result_after_its_calls_subprocess_ended_changes_nothing() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1"))
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
        with pytest.raises(Exception, match="SDK MCP server 'tai42' session closed"):
            await call
        assert daemon.answered == [frame.call_id]
        late = CallResultFrame(call_id=frame.call_id, ok=True, result=1)
        daemon.server.take_call_result(late)
        daemon.server.restart_between_turns()
        async with connected(daemon) as engine:
            assert await engine.tools() == [listed(STATUS)]
        assert len(daemon.frames) == 1

    asyncio.run(run())


def test_a_call_that_names_no_tool_use_is_refused() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            await daemon.announce("toolu_1")
            answer = await engine.request("tools/call", {"name": "status", "arguments": {}})
            refused = "call None was not announced by its PreToolUse hook"
            assert answer["result"] == text_result(refused, is_error=True)
            assert daemon.frames == []

    asyncio.run(run())


# --- A stop ---------------------------------------------------------------------------------


async def _drop(engine: Engine, call: asyncio.Task[Any]) -> None:
    """The engine drops its last request at an interrupt, as the SDK hands it on."""
    await engine.bridge.handle(
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": engine._last_id}}
    )
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call


def test_a_call_stopped_while_it_waits_for_its_turns_number_is_not_sent_under_the_next_turn() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            daemon.turn = asyncio.get_running_loop().create_future()
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1"))
            await asyncio.sleep(0.05)
            await _drop(engine, call)
            daemon.server.stop_turn()
            daemon.turn.set_result(4)
            await asyncio.sleep(0.05)
            assert daemon.frames == []

            await daemon.announce("toolu_2")
            following = asyncio.create_task(engine.call("toolu_2"))
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            assert frame.turn == 4
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=True, result=1))
            assert await following == text_result("1", is_error=False)

    asyncio.run(run())


def test_a_stopped_call_still_waited_for_is_an_error_result() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            # The stop is read between the call's announcement and its request.
            await daemon.announce("toolu_1")
            daemon.server.stop_turn()
            stopped = text_result("call toolu_1 was stopped with its turn", is_error=True)
            assert await engine.call("toolu_1") == stopped
            assert daemon.frames == []

    asyncio.run(run())


def test_a_stopped_call_whose_agent_is_known_later_is_sent_for_an_open_work_alone() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            await daemon.announce("toolu_1", "agent-of-the-turn")
            of_the_turn = asyncio.create_task(engine.call("toolu_1"))
            await daemon.announce("toolu_2", "agent-of-a-work")
            of_a_work = asyncio.create_task(engine.call("toolu_2"))
            await asyncio.sleep(0.05)
            daemon.server.stop_turn()
            daemon.agent("agent-of-the-turn").set_result(Binding(turn=4))
            daemon.agent("agent-of-a-work").set_result(Binding(turn=3, work_id="run-1"))
            stopped = text_result("call toolu_1 was stopped with its turn", is_error=True)
            assert await of_the_turn == stopped
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            assert (frame.turn, frame.work_id) == (3, "run-1")
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=True, result=1))
            assert await of_a_work == text_result("1", is_error=False)

    asyncio.run(run())


def test_a_call_sent_before_the_stop_ends_by_the_platforms_result() -> None:
    async def run() -> None:
        daemon = Daemon()
        async with listing_done(daemon) as engine:
            await daemon.announce("toolu_1")
            call = asyncio.create_task(engine.call("toolu_1"))
            (frame,) = await daemon.sent(1)
            assert isinstance(frame, CallFrame)
            daemon.server.stop_turn()
            stopped = f"call {frame.call_id} was stopped"
            daemon.server.take_call_result(CallResultFrame(call_id=frame.call_id, ok=False, error=stopped))
            assert await call == text_result(stopped, is_error=True)
            assert len(daemon.frames) == 1

    asyncio.run(run())
