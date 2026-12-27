"""The scripted Claude Code process behind the SDK's client: what it keeps, what it answers, what it writes and asks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    CLINotFoundError,
    ConversationResetMessage,
    HookMatcher,
    Message,
    PermissionResultAllow,
    PermissionResultDeny,
    ProcessError,
    ResultError,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from mcp import types
from mcp.server import Server

from . import _claude_sdk_fake
from . import _claude_sdk_frames as frames
from ._claude_sdk_fake import SETTINGS_TAKEN, Connected, Disconnected, Queried, Requested, ScriptedClaude
from ._waits import until


def _connected(
    body: Callable[[ScriptedClaude, ClaudeSDKClient], Awaitable[None]], options: ClaudeAgentOptions | None = None
) -> ScriptedClaude:
    """Run ``body`` on a connected client, and return the process it ran against."""

    async def run() -> ScriptedClaude:
        claude = ScriptedClaude()
        client = claude.client(options or ClaudeAgentOptions())
        await client.connect()
        try:
            await body(claude, client)
        finally:
            await client.disconnect()
        return claude

    return asyncio.run(run())


def _read(*played: frames.Frame) -> list[Message]:
    """The SDK's messages of the frames played."""
    read: list[Message] = []

    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        claude.session_id = "a-conversation"
        claude.play(*played, frames.result(text="the last"))
        async for message in client.receive_response():
            read.append(message)

    _connected(body)
    return read[:-1]


async def _send(client: ClaudeSDKClient, request: dict[str, Any], **wait: float) -> dict[str, Any]:
    query: Any = client._query
    return await query._send_control_request(request, **wait)


# --- What the code under test did -----------------------------------------------------------


def test_every_act_is_kept_in_order():
    options = ClaudeAgentOptions(model="a-model")

    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        async def prompt():
            yield {"type": "user", "message": {"role": "user", "content": "hello"}, "uuid": "u1"}

        claude.answer("interrupt", {"cancelled": ["u1"]})
        claude.answer("rewind_files", {})
        claude.answer("mcp_status", {"mcpServers": []})
        await client.query(prompt())
        stop = {"subtype": "interrupt", "cancel_queued": True}
        assert await _send(client, stop, timeout=9) == {"cancelled": ["u1"]}
        await client.rewind_files("u1")
        assert await client.get_mcp_status() == {"mcpServers": []}

    claude = _connected(body, options)
    message = {"type": "user", "message": {"role": "user", "content": "hello"}, "uuid": "u1", "session_id": "default"}
    stop = {"subtype": "interrupt", "cancel_queued": True}
    rewind = {"subtype": "rewind_files", "user_message_id": "u1"}
    assert claude.acts == [
        Connected(options),
        Queried(message),
        Requested(stop, 9),
        Requested(rewind, 60),
        Requested({"subtype": "mcp_status"}, 60),
        Disconnected(),
    ]
    assert claude.requests == [stop, rewind, {"subtype": "mcp_status"}]


def test_the_question_about_the_settings_is_answered_and_is_no_act():
    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        assert await _send(client, {"subtype": "get_settings"}, timeout=9) == SETTINGS_TAKEN
        assert claude.acts == [Connected(options)]

    options = ClaudeAgentOptions()
    _connected(body, options)


def test_next_returns_each_act_once_and_waits_for_the_one_to_come():
    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        await client.query("one")
        waiting = asyncio.create_task(_contents(claude, 2))
        await asyncio.sleep(0)
        await client.query("two")
        assert await waiting == ["one", "two"]

    async def _contents(claude: ScriptedClaude, count: int) -> list[str]:
        return [(await claude.next(Queried)).message["message"]["content"] for _ in range(count)]

    _connected(body)


def test_an_act_that_never_comes_fails_the_test(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_claude_sdk_fake, "PATIENCE_SECONDS", 0.01)

    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        with pytest.raises(AssertionError, match=r"^no further Queried came; the code under test did: Connected$"):
            await claude.next(Queried)

    _connected(body)
    with pytest.raises(AssertionError, match=r"^no further Connected came; the code under test did: nothing$"):
        asyncio.run(ScriptedClaude().next(Connected))


# --- The connect ----------------------------------------------------------------------------


def test_a_start_the_binary_refuses_is_refused_once():
    async def run() -> None:
        claude = ScriptedClaude()
        claude.refuse_connect("No conversation found with session ID: gone")
        with pytest.raises(ResultError) as refused:
            await claude.client(ClaudeAgentOptions(resume="gone")).connect()
        assert str(refused.value) == (
            "Claude Code returned an error result: No conversation found with session ID: gone (exit code: 1)"
        )
        client = claude.client(ClaudeAgentOptions())
        await client.connect()
        await client.disconnect()
        assert [type(act) for act in claude.acts] == [Connected, Connected, Disconnected]

    asyncio.run(run())


def test_a_start_the_transport_refuses():
    async def run() -> None:
        claude = ScriptedClaude()
        claude.refuse_connect(CLINotFoundError())
        with pytest.raises(CLINotFoundError, match=r"^Claude Code not found$"):
            await claude.client(ClaudeAgentOptions()).connect()
        assert [type(act) for act in claude.acts] == [Connected]

    asyncio.run(run())


def test_a_client_connects_again_to_a_new_process():
    async def run() -> None:
        claude = ScriptedClaude()
        client = claude.client(ClaudeAgentOptions(resume="a-conversation"))
        for _ in range(2):
            await client.connect()
            claude.play(frames.result())
            messages = [message async for message in client.receive_response()]
            assert [getattr(message, "session_id", None) for message in messages] == ["a-conversation"]
            await client.disconnect()

    asyncio.run(run())


# --- The answers to control requests --------------------------------------------------------


def test_a_refused_request_raises_the_sdks_exception():
    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        claude.refuse("rewind_files", "No file checkpoint found for this message.")
        with pytest.raises(Exception, match=r"^No file checkpoint found for this message\.$") as refused:
            await client.rewind_files("u1")
        assert type(refused.value) is Exception

    _connected(body)


def test_a_request_never_answered_meets_the_sdks_timeout_at_once():
    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        claude.never_answer("rewind_files")
        with pytest.raises(Exception, match=r"^Control request timeout: rewind_files$") as given_up:
            await client.rewind_files("u1")
        assert isinstance(given_up.value.__cause__, TimeoutError)
        assert (await claude.next(Requested)).timeout_seconds == 60

    _connected(body)


def test_a_held_request_waits_for_its_answer():
    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        claude.hold("interrupt")
        stopping = asyncio.create_task(_send(client, {"subtype": "interrupt"}))
        await claude.next(Requested)
        claude.play(frames.result())
        assert [type(message) async for message in client.receive_response()] == [ResultMessage]
        assert not stopping.done()
        claude.answer("interrupt", {"cancelled": []})
        assert await stopping == {"cancelled": []}

    _connected(body)


def test_a_request_the_test_did_not_script_fails():
    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        with pytest.raises(AssertionError, match=r"^the test scripts no answer to the control request interrupt$"):
            await client.interrupt()

    _connected(body)


# --- What the process writes ----------------------------------------------------------------


def test_a_turns_messages():
    origin = {"kind": "peer"}
    played = [
        frames.echo("u1", "hello"),
        frames.echo("u2", "more", origin=origin),
        frames.text_delta("he", parent_tool_use_id="t0"),
        frames.assistant(frames.text("hello"), frames.tool_use("t1", "Bash", {"command": "ls"}), uuids=["u1", "u2"]),
        frames.assistant(frames.text("inside"), parent_tool_use_id="t0"),
        frames.tool_result("t1", "a file", parent_tool_use_id="t0"),
        frames.tool_result("t1", [frames.text("no")], is_error=True),
        frames.interrupted_note(),
    ]
    echoed, attributed, delta, reply, nested, result, failed, note = _read(*played)
    assert isinstance(echoed, UserMessage)
    assert (echoed.uuid, echoed.content, echoed.origin) == ("u1", "hello", None)
    assert isinstance(attributed, UserMessage)
    assert attributed.origin == origin
    assert isinstance(delta, StreamEvent)
    assert (delta.event["delta"], delta.parent_tool_use_id) == ({"type": "text_delta", "text": "he"}, "t0")
    assert isinstance(reply, AssistantMessage)
    assert reply.content == [TextBlock("hello"), ToolUseBlock("t1", "Bash", {"command": "ls"})]
    assert (reply.user_message_uuid, reply.user_message_uuids) == ("u2", ["u1", "u2"])
    assert isinstance(nested, AssistantMessage)
    assert (nested.parent_tool_use_id, nested.user_message_uuids) == ("t0", None)
    assert isinstance(result, UserMessage)
    assert (result.content, result.parent_tool_use_id) == ([ToolResultBlock("t1", "a file", False)], "t0")
    assert isinstance(failed, UserMessage)
    assert failed.content == [ToolResultBlock("t1", [{"type": "text", "text": "no"}], True)]
    assert isinstance(note, UserMessage)
    assert note.content == [TextBlock("[Request interrupted by user]")]


def test_the_results():
    origin = {"kind": "task-notification"}
    read: list[ResultMessage] = []

    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        bound = "Reached maximum number of turns (1)"
        claude.play(
            frames.result("u1", "u2", text="hi", total_cost_usd=0.5, input_tokens=3, output_tokens=4),
            frames.result(origin=origin),
            frames.error_result("u3", subtype="error_max_turns", errors=[bound], terminal_reason="max_turns"),
            frames.interrupted_result("u4"),
        )
        async for message in client.receive_messages():
            assert isinstance(message, ResultMessage)
            read.append(message)
            if len(read) == 4:
                return

    _connected(body)
    completed, unasked, bounded, interrupted = read
    assert (completed.result, completed.total_cost_usd, completed.is_error) == ("hi", 0.5, False)
    assert completed.usage == {
        "input_tokens": 3,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 4,
    }
    assert (completed.user_message_uuid, completed.user_message_uuids) == ("u2", ["u1", "u2"])
    assert (unasked.origin, unasked.user_message_uuid, unasked.user_message_uuids) == (origin, None, None)
    assert (bounded.subtype, bounded.errors) == ("error_max_turns", ["Reached maximum number of turns (1)"])
    assert (bounded.terminal_reason, bounded.result, bounded.is_error) == ("max_turns", None, True)
    assert (interrupted.subtype, interrupted.terminal_reason) == ("error_during_execution", "aborted_streaming")
    assert interrupted.user_message_uuids == ["u4"]


def test_the_processs_state_and_its_tasks():
    server = {"name": "docs", "status": "failed", "source": "dynamic"}
    played = [
        frames.state_changed("running"),
        frames.init(server),
        frames.bridge_state("failed", detail="Remote Control is off."),
        frames.command_lifecycle("u1", "queued"),
        frames.conversation_reset("another-conversation"),
        frames.task_started("a1", run_id="r1", tool_use_id="t1"),
        frames.task_started(
            "a2", run_id="r2", tool_use_id="t2", is_backgrounded=False, spawn_depth=2, parent_task_id="a1"
        ),
        frames.task_progress("a1", run_id="r1", tool_use_id="t1"),
        frames.task_updated("a1", run_id="r1", patch={"status": "completed"}),
        frames.task_notification("a1", run_id="r1", tool_use_id="t1", output_file="/tmp/a1.output"),
    ]
    state, init, bridge, reset, started, nested, progress, updated, notified = _read(*played)
    assert isinstance(state, SystemMessage)
    assert (state.subtype, state.data["state"]) == ("session_state_changed", "running")
    assert isinstance(init, SystemMessage)
    assert (init.subtype, init.data["mcp_servers"], init.data["session_id"]) == ("init", [server], "a-conversation")
    assert isinstance(bridge, SystemMessage)
    assert (bridge.data["state"], bridge.data["detail"]) == ("failed", "Remote Control is off.")
    assert isinstance(reset, ConversationResetMessage)
    assert (reset.session_id, reset.new_conversation_id) == ("a-conversation", "another-conversation")
    assert isinstance(started, TaskStartedMessage)
    assert (started.task_id, started.tool_use_id, started.task_type) == ("a1", "t1", "local_agent")
    assert (started.data["run_id"], started.data["is_backgrounded"], "parent_task_id" in started.data) == (
        "r1",
        True,
        False,
    )
    assert isinstance(nested, TaskStartedMessage)
    assert (nested.data["spawn_depth"], nested.data["parent_task_id"]) == (2, "a1")
    assert isinstance(progress, TaskProgressMessage)
    assert isinstance(updated, TaskUpdatedMessage)
    assert (updated.task_id, updated.status) == ("a1", "completed")
    assert isinstance(notified, TaskNotificationMessage)
    assert (notified.status, notified.summary, notified.output_file) == ("completed", "done", "/tmp/a1.output")
    assert notified.data["summary_is_report"] is True


def test_a_process_that_exits_with_0_ends_the_messages_and_says_no_error():
    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        claude.play(frames.result())
        claude.die(0)
        assert [type(message) async for message in client.receive_messages()] == [ResultMessage]

    _connected(body)


def test_a_process_that_dies_under_its_client():
    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        claude.hold("interrupt")
        stopping = asyncio.create_task(_send(client, {"subtype": "interrupt"}))
        await claude.next(Requested)
        claude.die(3)
        with pytest.raises(ProcessError, match=r"^Command failed with exit code 3") as died:
            [message async for message in client.receive_messages()]
        assert died.value.exit_code == 3
        with pytest.raises(ProcessError):
            await stopping
        with pytest.raises(CLIConnectionError, match=r"^Cannot write to terminated process \(exit code: 3\)$"):
            await client.query("more")
        with pytest.raises(AssertionError, match=r"^no Claude Code process is connected$"):
            claude.play(frames.result())

    _connected(body)


def test_the_processs_stderr():
    lines: list[str] = []

    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        claude.write_stderr("a line")

    _connected(body, ClaudeAgentOptions(stderr=lines.append))
    _connected(body)
    assert lines == ["a line"]


# --- What the process asks ------------------------------------------------------------------


def test_a_permission_question():
    asked: list[tuple[str, dict[str, Any], str | None, str | None]] = []

    async def decide(tool_name: str, tool_input: dict[str, Any], context: Any):
        asked.append((tool_name, tool_input, context.tool_use_id, context.agent_id))
        if tool_name == "Bash":
            return PermissionResultDeny(message="no")
        if tool_name == "Write":
            raise LookupError("no such question")
        return PermissionResultAllow()

    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        allowed = await claude.ask_permission("Read", {"file_path": "a"}, tool_use_id="t1")
        assert allowed == {"behavior": "allow", "updatedInput": {"file_path": "a"}}
        denied = await claude.ask_permission("Bash", {"command": "ls"}, tool_use_id="t2", agent_id="a1")
        assert denied == {"behavior": "deny", "message": "no"}
        with pytest.raises(RuntimeError, match=r"^no such question$"):
            await claude.ask_permission("Write", {}, tool_use_id="t3")

    _connected(body, ClaudeAgentOptions(can_use_tool=decide))
    assert asked == [
        ("Read", {"file_path": "a"}, "t1", None),
        ("Bash", {"command": "ls"}, "t2", "a1"),
        ("Write", {}, "t3", None),
    ]


def test_a_question_withdrawn_and_one_whose_process_dies():
    events: list[str] = []

    async def decide(tool_name: str, tool_input: dict[str, Any], context: Any):
        events.append("asked")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("withdrawn")
            raise
        raise AssertionError("the question was answered")

    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        async def ask() -> asyncio.Task[dict[str, Any]]:
            count = len(events)
            asking = asyncio.create_task(claude.ask_permission("Bash", {}, tool_use_id="t1"))
            await until(lambda: len(events) != count)
            return asking

        withdrawn = await ask()
        withdrawn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await withdrawn
        await until(lambda: events[-1] == "withdrawn")
        abandoned = await ask()
        claude.die()
        with pytest.raises(ConnectionError, match=r"^the Claude Code process ended before the answer$"):
            await abandoned

    _connected(body, ClaudeAgentOptions(can_use_tool=decide))
    assert events == ["asked", "withdrawn", "asked", "withdrawn"]


def test_an_in_process_servers_tools():
    server = Server("local")
    metas: list[Any] = []
    hooked: list[tuple[Any, Any, str | None]] = []

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [types.Tool(name="echo", description="Echo", inputSchema={"type": "object"})]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
        meta = server.request_context.meta
        metas.append(meta and meta.model_dump(exclude_none=True))
        return [types.TextContent(type="text", text=f"{name} {arguments}")]

    async def announce(hook_input: Any, tool_use_id: str | None, context: Any) -> Any:
        hooked.append((hook_input["tool_name"], hook_input.get("agent_id"), tool_use_id))
        return {}

    async def body(claude: ScriptedClaude, client: ClaudeSDKClient) -> None:
        assert [tool["name"] for tool in await claude.list_tools("local")] == ["echo"]
        result = await claude.call_tool("local", "echo", {"a": 1}, tool_use_id="t1", agent_id="a1")
        assert result["content"] == [{"type": "text", "text": "echo {'a': 1}"}]
        await claude.call_tool("local", "echo", {}, tool_use_id="t2", announced=False)
        with pytest.raises(RuntimeError, match=r"^Server 'other' not found$"):
            await claude.call_tool("other", "echo", {}, tool_use_id="t3")

    hooks = [
        HookMatcher(matcher="mcp__local__.*", hooks=[announce]),
        HookMatcher(matcher="Bash", hooks=[announce]),
        HookMatcher(hooks=[announce]),
    ]
    servers: Any = {"local": {"type": "sdk", "name": "local", "instance": server}}
    _connected(body, ClaudeAgentOptions(mcp_servers=servers, hooks={"PreToolUse": hooks}))
    assert metas == [{"claudecode/toolUseId": "t1"}, {"claudecode/toolUseId": "t2"}]
    assert hooked == [("mcp__local__echo", "a1", "t1")] * 2 + [("mcp__other__echo", None, "t3")]
