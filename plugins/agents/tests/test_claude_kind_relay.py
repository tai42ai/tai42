"""One relay: the exec it is, what is read of it, and each way it ends."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.sandbox import SandboxError, SandboxExecTimeoutError, SandboxStreamExit

from tai42_agents.claude_code.engine.codec import ProtocolFault, write_up_frame
from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE
from tai42_agents.claude_code.engine.protocol import EngineEvent, EventFrame, RelayEndFrame, TakenFrame, UpFrame
from tai42_agents.claude_code.kind.relay import Relay, RelayEnd, RelaySettings

from ._session_runtime_fake import ENGINE_HOME, SESSION_HOME, FakeExecHandle, FakeSessionSandbox

SETTINGS = RelaySettings(frame_max_bytes=200, exec_output_bytes=5000, exec_timeout_seconds=60)
PAST = datetime(2000, 1, 1, tzinfo=UTC)


def _bytes(frame: UpFrame) -> bytes:
    return write_up_frame(frame, max_body_bytes=10_000, store=lambda path, data: None)


async def _started(sandbox: FakeSessionSandbox, expires_at: datetime = PAST) -> tuple[Relay, FakeExecHandle]:
    relay = await Relay.start(sandbox, SESSION_HOME, SETTINGS, expires_at=expires_at)
    return relay, sandbox.started.get_nowait()


def test_the_exec_joins_the_engine_with_the_workspace_the_output_bound_and_the_sessions_deadline() -> None:
    async def scenario() -> None:
        relay, handle = await _started(FakeSessionSandbox(), datetime.now(UTC) + timedelta(hours=1))
        assert handle.call.argv == ["python3", "-m", "engine.tai_engine", "attach"]
        assert handle.call.cwd == ENGINE_HOME
        assert handle.call.env == {
            WORKSPACE_VARIABLE: FakeSessionSandbox.root,
            "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES": "5000",
        }
        assert handle.call.timeout_seconds is not None
        assert 3590 < handle.call.timeout_seconds <= 3600
        await relay.close()
        assert handle.killed

    asyncio.run(scenario())


def test_a_relay_past_the_sessions_deadline_lives_one_execs_deadline() -> None:
    async def scenario() -> None:
        relay, handle = await _started(FakeSessionSandbox())
        assert handle.call.timeout_seconds == 60
        await relay.close()

    asyncio.run(scenario())


def test_a_frame_is_read_whole_however_its_bytes_come() -> None:
    async def scenario() -> None:
        sandbox = FakeSessionSandbox(files={".outbox/1/frames/4": b'{"text":"whole"}'})
        relay, handle = await _started(sandbox)
        for byte in _bytes(TakenFrame(id="a")):
            handle.send(bytes([byte]))
        handle.send(b"a warning", "stderr")
        body = (
            b'{"v":2,"type":"event","seq":4,"turn":1,"event":{"name":"message.final"},'
            b'"spilled":{"member":"event.data","path":".outbox/1/frames/4","bytes":16}}'
        )
        handle.send(b"%d\n%b" % (len(body), body))
        assert await relay.read(sandbox.get_file) == TakenFrame(id="a")
        assert await relay.read(sandbox.get_file) == EventFrame(
            seq=4, turn=1, event=EngineEvent(name="message.final", data={"text": "whole"})
        )
        await relay.close()

    asyncio.run(scenario())


def test_what_is_no_frame_and_a_body_over_the_bound_are_the_fault() -> None:
    async def scenario() -> None:
        relay, handle = await _started(FakeSessionSandbox())
        handle.send(b"201\n")
        with pytest.raises(ProtocolFault, match=r"^a frame's length over the bound of 200 bytes: 201$"):
            await relay.read(FakeSessionSandbox().get_file)
        await relay.close()

    asyncio.run(scenario())


ENDS: list[tuple[Callable[[FakeExecHandle], None], RelayEnd, str | None]] = [
    (lambda handle: handle.exit(0), RelayEnd.CLOSED, None),
    (lambda handle: handle.exit(3), RelayEnd.REFUSED, None),
    (
        lambda handle: (handle.send(b"KeyError: no bound\n", "stderr"), handle.exit(1))[1],
        RelayEnd.FAILED,
        "exit status 1: KeyError: no bound",
    ),
    (lambda handle: handle.exit(137, output_truncated=True), RelayEnd.KILLED, None),
    (
        lambda handle: handle.fail(SandboxExecTimeoutError(timeout_seconds=1, stdout_len=0, stderr_len=0)),
        RelayEnd.DEADLINE,
        None,
    ),
    (lambda handle: handle.fail(SandboxError("the exec was lost")), RelayEnd.FAILED, "the exec was lost"),
    (lambda handle: (handle.send(_bytes(RelayEndFrame())), handle.exit(0))[1], RelayEnd.OUTPUT_BOUND, None),
]


@pytest.mark.parametrize(("finish", "end", "failure"), ENDS)
def test_a_relay_ends_with_its_reason_after_the_last_whole_frame(
    finish: Callable[[FakeExecHandle], None], end: RelayEnd, failure: str | None
) -> None:
    async def scenario() -> None:
        sandbox = FakeSessionSandbox()
        relay, handle = await _started(sandbox)
        handle.send(_bytes(TakenFrame(id="a")))
        finish(handle)
        assert await relay.read(sandbox.get_file) == TakenFrame(id="a")
        assert relay.end is None
        assert await relay.read(sandbox.get_file) is None
        assert (relay.end, relay.failure) == (end, failure)
        await relay.close()

    asyncio.run(scenario())


def test_an_output_failure_the_sandbox_does_not_name_raises_at_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _broken(handle: FakeExecHandle) -> AsyncIterator[SandboxStreamExit]:
        raise ZeroDivisionError("a bug")
        yield SandboxStreamExit(exit_code=0)

    monkeypatch.setattr(FakeExecHandle, "output", property(_broken))

    async def scenario() -> None:
        relay, handle = await _started(FakeSessionSandbox())
        with pytest.raises(ZeroDivisionError, match=r"^a bug$"):
            await relay.read(FakeSessionSandbox().get_file)
        await relay.close()
        assert handle.killed

    asyncio.run(scenario())


def test_a_write_reaches_the_exec_until_it_ended() -> None:
    async def scenario() -> None:
        relay, handle = await _started(FakeSessionSandbox())
        await relay.write(b"frame")
        assert handle.written.get_nowait() == b"frame"
        handle.exit(0)
        with pytest.raises(SandboxError):
            await relay.write(b"frame")
        await relay.close()

    asyncio.run(scenario())


def test_an_exec_the_sandbox_does_not_start_raises_its_error() -> None:
    async def scenario() -> None:
        sandbox = FakeSessionSandbox()
        sandbox.start_error = SandboxError("no exec")
        with pytest.raises(SandboxError, match=r"^no exec$"):
            await Relay.start(sandbox, SESSION_HOME, SETTINGS, expires_at=PAST)

    asyncio.run(scenario())
