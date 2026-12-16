"""The doubles of the session's runtime and its sandbox keep to the contract they stand for."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.agent_kinds import (
    BackgroundStartedEvent,
    BridgeCallResult,
    BridgeToolDefinition,
    EngineOrigin,
    HoldEnded,
    RuntimeRefused,
    SessionRuntime,
    TurnRuntime,
    WorkRuntime,
    WorkStarted,
)
from tai42_contract.interactions.models.formats import AnswerFormat
from tai42_contract.sandbox import (
    SandboxError,
    SandboxExecTimeoutError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotADirectoryError,
    SandboxNotATarStreamError,
    SandboxPathOutsideWorkspaceError,
    SandboxRefusedError,
    SandboxStreamChunk,
    SandboxStreamExit,
)

from ._session_runtime_fake import FakeExecHandle, FakeSessionRuntime, FakeSessionSandbox, FakeWorkRuntime, tar_of
from ._waits import DEADLINE_SECONDS


async def _started(sandbox: FakeSessionSandbox) -> FakeExecHandle:
    await sandbox.exec_start(["engine"], timeout_seconds=5)
    return sandbox.started.get_nowait()


def test_an_interactive_exec_gives_the_output_sent_then_its_exit() -> None:
    async def scenario() -> None:
        handle = await _started(FakeSessionSandbox())
        await handle.write_stdin(b"in")
        handle.send(b"out")
        handle.exit(0, output_truncated=True)
        assert handle.written.get_nowait() == b"in"
        assert [item async for item in handle.output] == [
            SandboxStreamChunk(stream="stdout", data=b"out"),
            SandboxStreamExit(exit_code=0, output_truncated=True),
        ]
        assert [item async for item in handle.output] == []
        with pytest.raises(SandboxError):
            await handle.write_stdin(b"late")

    asyncio.run(scenario())


def test_a_kill_ends_the_output_once_and_leaves_an_exits_own_status() -> None:
    async def scenario() -> None:
        handle = await _started(FakeSessionSandbox())
        await handle.kill()
        await handle.kill()
        assert [item async for item in handle.output] == [SandboxStreamExit(exit_code=-9)]

        exited = await _started(FakeSessionSandbox())
        exited.exit(3)
        await exited.kill()
        assert [item async for item in exited.output] == [SandboxStreamExit(exit_code=3)]

    asyncio.run(scenario())


def test_an_exec_fails_with_the_error_the_test_gives() -> None:
    async def scenario() -> None:
        sandbox = FakeSessionSandbox()
        handle = await _started(sandbox)
        handle.fail(SandboxExecTimeoutError(timeout_seconds=5, stdout_len=0, stderr_len=0))
        with pytest.raises(SandboxExecTimeoutError):
            await anext(handle.output)
        sandbox.start_error = SandboxError("no exec")
        with pytest.raises(SandboxError, match=r"^no exec$"):
            await sandbox.exec_start(["engine"], timeout_seconds=5)

    asyncio.run(scenario())


def test_the_workspaces_files_are_read_listed_and_packed_as_written() -> None:
    async def scenario() -> None:
        sandbox = FakeSessionSandbox(files={"a/one": b"1"})
        await sandbox.put_file("./a/two", b"22")
        await sandbox.put_file("b", tar_of({"c/three": b"333"}), directory=True)
        assert sandbox.files == {"a/one": b"1", "a/two": b"22", "b/c/three": b"333"}
        assert await sandbox.get_file("a/two") == b"22"
        assert [(entry.name, entry.kind, entry.bytes) for entry in await sandbox.list_dir("a")] == [
            ("one", "file", 1),
            ("two", "file", 2),
        ]
        assert [(entry.name, entry.kind) for entry in await sandbox.list_dir(".")] == [
            ("a", "dir"),
            ("b", "dir"),
        ]
        copy = FakeSessionSandbox()
        await copy.put_file(".", await sandbox.get_file("b", directory=True), directory=True)
        assert copy.files == {"c/three": b"333"}

    asyncio.run(scenario())


def test_the_files_verbs_refuse_what_the_contract_refuses() -> None:
    async def scenario() -> None:
        sandbox = FakeSessionSandbox(files={"a/one": b"1"})
        for path in ("/etc/x", "../x", "a/../../x"):
            with pytest.raises(SandboxPathOutsideWorkspaceError):
                await sandbox.put_file(path, b"")
        with pytest.raises(SandboxIsADirectoryError):
            await sandbox.put_file("a", b"")
        with pytest.raises(SandboxIsADirectoryError):
            await sandbox.get_file("a")
        with pytest.raises(SandboxRefusedError):
            await sandbox.put_file("a/one/two", b"")
        with pytest.raises(SandboxNotATarStreamError):
            await sandbox.put_file("a", b"no tar", directory=True)
        with pytest.raises(SandboxFileNotFoundError):
            await sandbox.get_file("none")
        with pytest.raises(SandboxFileNotFoundError):
            await sandbox.list_dir("none")
        with pytest.raises(SandboxNotADirectoryError):
            await sandbox.list_dir("a/one")
        assert sandbox.files == {"a/one": b"1"}

    asyncio.run(scenario())


def test_the_runtime_and_those_it_binds_are_the_contracts() -> None:
    async def scenario() -> None:
        fake = FakeSessionRuntime()
        runtime: SessionRuntime = fake
        turn: TurnRuntime = await runtime.open_turn(EngineOrigin(kind="timer"), "engine:1")
        assert (turn.turn, fake.turns[0].frame_id, fake.next_turn) == (1, "engine:1", 2)
        await turn.end("peer")
        assert fake.turns[0].ended == ["peer"]
        with pytest.raises(RuntimeRefused, match=r"^work w is not open$"):
            runtime.work("w")
        fake.works["w"] = FakeWorkRuntime("w")
        work: WorkRuntime = runtime.work("w")
        event = BackgroundStartedEvent(frame_id="engine:3", data=WorkStarted(work_id="w", label="a task"))
        await work.emit(event)
        await turn.emit(event)
        assert (fake.works["w"].events, fake.turns[0].events) == ([event], [event])
        await runtime.fail("code", "message")
        assert fake.failures == [("code", "message")]
        assert (
            await runtime.ask("Go on?", AnswerFormat.TEXT, on_expiry="resume", frame_id="engine:2") == "session-ask-1"
        )
        assert fake.asks[0].frame_id == "engine:2"

    asyncio.run(scenario())


def test_the_runtime_refuses_a_turn_and_a_dropped_sandbox() -> None:
    async def scenario() -> None:
        fake = FakeSessionRuntime()
        fake.open_turn_refusal = RuntimeRefused("a turn is running")
        with pytest.raises(RuntimeRefused, match=r"^a turn is running$"):
            await fake.open_turn(EngineOrigin(kind="timer"), "engine:1")
        assert fake.sandbox is fake.compute
        fake.compute = None
        with pytest.raises(RuntimeRefused, match=r"^session session-1 has no compute up$"):
            _ = fake.sandbox

    asyncio.run(scenario())


def test_the_runtime_tells_of_its_holds_end() -> None:
    async def scenario() -> None:
        fake = FakeSessionRuntime()
        waiting = asyncio.create_task(fake.wait_hold_end())
        await asyncio.sleep(0)
        assert not fake.hold_ended
        assert not waiting.done()
        fake.end_hold()
        await asyncio.wait_for(waiting, DEADLINE_SECONDS)
        assert fake.hold_ended
        await asyncio.wait_for(fake.wait_hold_end(), DEADLINE_SECONDS)

    asyncio.run(scenario())


def test_the_runtime_refuses_a_failure_an_engines_end_and_a_turn_after_its_holds_end() -> None:
    async def scenario() -> None:
        fake = FakeSessionRuntime()
        fake.end_hold()
        with pytest.raises(HoldEnded):
            await fake.fail("code", "message")
        with pytest.raises(HoldEnded):
            await fake.engine_gone("gone")
        with pytest.raises(HoldEnded):
            await fake.open_turn(EngineOrigin(kind="timer"), "engine:1")
        assert (fake.failures, fake.gone, fake.turns, fake.next_turn) == ([], [], [], 1)

    asyncio.run(scenario())


def test_the_bridge_lists_describes_and_calls_its_tools() -> None:
    async def scenario() -> None:
        tool = BridgeToolDefinition(name="relay_send", description="Send an event", schema={"type": "object"})
        bridge = FakeSessionRuntime(tools=[tool]).bridge
        assert [listed.name for listed in await bridge.list()] == ["relay_send"]
        assert await bridge.describe("relay_send") == tool
        with pytest.raises(RuntimeRefused, match=r"^tool other is not in the session's reach$"):
            await bridge.describe("other")
        assert [found.name for found in await bridge.search("event", 1)] == ["relay_send"]
        assert await bridge.search("nothing") == []
        bridge.on_call = lambda call: BridgeCallResult(ok=True, result=call.arguments)
        assert (await bridge.call("c1", "relay_send", {"a": 1})).result == {"a": 1}
        assert bridge.calls[0].call_id == "c1"

    asyncio.run(scenario())
