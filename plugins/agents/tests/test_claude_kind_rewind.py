"""The rewind on the holder's side: the engine's answer, what its end left, and the ends that are not its own."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import RewindResult, SessionRuntime
from tai42_contract.sandbox import ExecResult, SandboxExecTimeoutError

from tai42_agents.claude_code.engine.codec import write_up_frame
from tai42_agents.claude_code.engine.protocol import (
    AttachFrame,
    FatalFrame,
    FrameError,
    HelloFrame,
    RewindResultFrame,
    UpFrame,
)
from tai42_agents.claude_code.kind.delivery import (
    ENGINE_ENDED,
    RELAY_CLOSED,
    RELAY_KILLED,
    Delivery,
    DeliveryActs,
    DeliveryEndedError,
    HoldDroppedError,
    RelayFailedError,
)
from tai42_agents.claude_code.kind.relay import RelaySettings
from tai42_agents.claude_code.kind.rewind import RewindRefusedError, rewind_conversation
from tai42_agents.claude_code.settings import claude_code_settings

from ._session_runtime_fake import ExecCall, FakeExecHandle, FakeSessionRuntime

SETTINGS = RelaySettings(frame_max_bytes=10_000, exec_output_bytes=50_000, exec_timeout_seconds=60)
ATTACH = AttachFrame(acknowledged=None, turn=None, asks=[])
HELLO = HelloFrame(engine_id="life", sdk_version="1", state="idle")
STATE_COMMAND = "python3 -m engine.tai_engine rewind-state 3"
UNREAD = "the engine ended during the rewind to turn 3 and its home could not be read: {}; rewind again"


class Session:
    """One hold's delivery, the engine the test plays on each relay, and the ends the kind was told of."""

    def __init__(self) -> None:
        self.runtime = FakeSessionRuntime()
        self.sandbox = self.runtime.sandbox
        self.ends: list[str] = []

        async def ended(runtime: SessionRuntime, cause: object) -> None:
            self.ends.append(str(cause))

        async def relay_killed(runtime: SessionRuntime, message: str) -> bool:
            return False

        async def act(runtime: SessionRuntime, frame: Any) -> None:
            raise AssertionError(f"no act is asked for: {frame}")

        acts = DeliveryActs(
            act=act, engine_gone=ended, protocol_fault=ended, relay_killed=relay_killed, act_failed=ended
        )
        self.delivery = Delivery(self.runtime, acts)

    async def relay(self, *frames: UpFrame) -> FakeExecHandle:
        """The next relay the holder started, its ``attach`` read and ``frames`` sent on it."""
        handle = await asyncio.wait_for(self.sandbox.started.get(), 5)
        assert (await read(handle))["type"] == "attach"
        send(handle, *frames)
        return handle

    async def open(self) -> FakeExecHandle:
        opening = asyncio.create_task(self.delivery.open(ATTACH, SETTINGS))
        handle = await self.relay(HELLO)
        await opening
        return handle

    async def asked(self) -> tuple[asyncio.Task[RewindResult], FakeExecHandle, dict[str, Any]]:
        """A rewind to before turn 3 that waits, the relay it was sent on, and its frame."""
        handle = await self.open()
        rewinding = asyncio.create_task(self.rewind())
        return rewinding, handle, await read(handle)

    async def rewind(self) -> RewindResult:
        return await asyncio.wait_for(rewind_conversation(self.runtime, self.delivery, 3), 5)

    async def end_engine(self, handle: FakeExecHandle, *frames: UpFrame) -> None:
        send(handle, *frames)
        handle.exit(0)
        (await self.relay()).exit(3)


def send(handle: FakeExecHandle, *frames: UpFrame) -> None:
    for frame in frames:
        handle.send(write_up_frame(frame, max_body_bytes=10_000, store=lambda path, data: None))


async def read(handle: FakeExecHandle) -> dict[str, Any]:
    data = await asyncio.wait_for(handle.written.get(), 5)
    return json.loads(data.split(b"\n", 1)[1])


def run(scenario: Callable[[Session], Awaitable[None]]) -> None:
    async def main() -> None:
        session = Session()
        try:
            await scenario(session)
        finally:
            await session.delivery.close()

    asyncio.run(main())


def printed(stdout: str) -> Callable[[ExecCall], ExecResult]:
    return lambda call: ExecResult(exit_code=0, stdout=stdout, stderr="")


@pytest.fixture(autouse=True)
def deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_BASE_IMAGE", "registry.example/claude@sha256:" + "a" * 64)
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS", "7")
    claude_code_settings.cache_clear()
    yield
    claude_code_settings.cache_clear()


# --- The engine's answer --------------------------------------------------------------------


@pytest.mark.parametrize("files_restored", [True, False])
def test_the_engines_result_is_the_rewinds(files_restored: bool) -> None:
    async def scenario(session: Session) -> None:
        rewinding, handle, frame = await session.asked()
        assert (frame["type"], frame["turn"]) == ("rewind", 3)
        send(handle, RewindResultFrame(id=frame["id"], files_restored=files_restored))
        assert await rewinding == RewindResult(files_restored=files_restored)
        assert session.sandbox.execs == []

    run(scenario)


def test_the_engines_refusal_is_raised_with_its_text() -> None:
    refusal = "the engine is running a turn of its own: rewind once it ends"

    async def scenario(session: Session) -> None:
        rewinding, handle, frame = await session.asked()
        error = FrameError(code="rewind_refused", message=refusal)
        send(handle, RewindResultFrame(id=frame["id"], error=error))
        with pytest.raises(RewindRefusedError) as raised:
            await rewinding
        assert str(raised.value) == refusal
        assert session.sandbox.execs == []

    run(scenario)


def test_a_rewind_whose_relay_ended_is_sent_again_on_the_next() -> None:
    async def scenario(session: Session) -> None:
        rewinding, first, frame = await session.asked()
        first.exit(0)
        second = await session.relay(HELLO)
        assert await read(second) == frame
        send(second, RewindResultFrame(id=frame["id"], files_restored=True))
        assert await rewinding == RewindResult(files_restored=True)

    run(scenario)


# --- The engine's end inside the rewind -----------------------------------------------------


@pytest.mark.parametrize(("state", "files_restored"), [("done true\n", True), ("done false\n", False)])
def test_a_rewind_done_before_the_engines_end_gives_its_result(state: str, files_restored: bool) -> None:
    async def scenario(session: Session) -> None:
        session.sandbox.on_exec = printed(state)
        rewinding, handle, _ = await session.asked()
        await session.end_engine(handle)
        assert await rewinding == RewindResult(files_restored=files_restored)
        assert session.sandbox.execs == [
            ExecCall(
                argv=["python3", "-m", "engine.tai_engine", "rewind-state", "3"],
                cwd="/home/sandbox/.tai42",
                env={"HOME": "/home/sandbox"},
                stdin=None,
                timeout_seconds=7,
            )
        ]
        assert session.ends == [ENGINE_ENDED]
        assert session.runtime.failures == []

    run(scenario)


async def refusal_at_the_end(session: Session, *last_frames: UpFrame) -> str:
    rewinding, handle, _ = await session.asked()
    await session.end_engine(handle, *last_frames)
    with pytest.raises(RewindRefusedError) as raised:
        await rewinding
    assert len(session.sandbox.execs) == 1
    assert session.runtime.failures == []
    return str(raised.value)


def test_a_rewind_left_unfinished_says_that_the_files_may_have_moved() -> None:
    async def scenario(session: Session) -> None:
        session.sandbox.on_exec = printed("pending\n")
        assert await refusal_at_the_end(session) == (
            "the engine ended during the rewind to turn 3; the files may be restored to its point already and the "
            "conversation is not cut: rewind again to finish it"
        )

    run(scenario)


@pytest.mark.parametrize(
    ("last_frames", "text"),
    [((), ENGINE_ENDED), ((FatalFrame(message="OSError: no space"),), "OSError: no space")],
)
def test_a_rewind_not_begun_is_refused_with_the_engines_end(last_frames: tuple[UpFrame, ...], text: str) -> None:
    async def scenario(session: Session) -> None:
        session.sandbox.on_exec = printed("none\n")
        assert await refusal_at_the_end(session, *last_frames) == text

    run(scenario)


def _past_its_deadline(call: ExecCall) -> ExecResult:
    raise SandboxExecTimeoutError(timeout_seconds=7, stdout_len=0, stderr_len=0)


@pytest.mark.parametrize(
    ("end", "failure"),
    [
        (
            lambda call: ExecResult(exit_code=1, stdout="", stderr="ValueError: not a record\n"),
            f"{STATE_COMMAND} failed (1): ValueError: not a record",
        ),
        (_past_its_deadline, "sandbox exec exceeded its 7s timeout (stdout 0 bytes, stderr 0 bytes)"),
        (
            lambda call: ExecResult(exit_code=-9, stdout="", stderr="", output_truncated=True),
            f"the output of {STATE_COMMAND} passed the sandbox exec bound; set TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES "
            "under TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES",
        ),
        (printed("done\n"), "the engine's rewind-state printed 'done'"),
        (printed(""), "the engine's rewind-state printed ''"),
    ],
)
def test_a_home_that_could_not_be_read_is_refused_with_why(end: Callable[[ExecCall], ExecResult], failure: str) -> None:
    async def scenario(session: Session) -> None:
        session.sandbox.on_exec = end
        assert await refusal_at_the_end(session) == UNREAD.format(failure)

    run(scenario)


def test_an_engine_that_ended_before_the_rewind_is_read_as_one_that_ended_inside_it() -> None:
    async def scenario(session: Session) -> None:
        session.sandbox.on_exec = printed("none\n")
        await session.end_engine(await session.open())
        await asyncio.wait_for(session.delivery.wait_end(), 5)
        with pytest.raises(RewindRefusedError) as raised:
            await session.rewind()
        assert str(raised.value) == ENGINE_ENDED
        # The next engine is sent no rewind that was refused.
        handle = await session.open()
        await asyncio.sleep(0)
        assert handle.written.empty()

    run(scenario)


def test_a_rewind_with_no_engine_started_raises() -> None:
    async def scenario(session: Session) -> None:
        with pytest.raises(RuntimeError, match=r"^a rewind before the session's engine was started$"):
            await session.rewind()

    run(scenario)


# --- The relays' end that is not the engine's -----------------------------------------------


def test_a_relay_the_sandbox_killed_ends_the_wait_with_its_message() -> None:
    async def scenario(session: Session) -> None:
        rewinding, handle, _ = await session.asked()
        handle.exit(-9, output_truncated=True)
        with pytest.raises(DeliveryEndedError) as raised:
            await rewinding
        assert isinstance(raised.value.cause, RelayFailedError)
        assert str(raised.value) == RELAY_KILLED
        assert session.sandbox.execs == []

    run(scenario)


def test_a_fault_of_the_protocol_ends_the_wait_with_its_message() -> None:
    async def scenario(session: Session) -> None:
        rewinding, handle, _ = await session.asked()
        handle.send(b"no frame\n")
        with pytest.raises(DeliveryEndedError) as raised:
            await rewinding
        assert isinstance(raised.value.cause, RelayFailedError)
        assert [str(raised.value)] == session.ends
        assert session.sandbox.execs == []

    run(scenario)


def test_the_holds_end_ends_the_wait() -> None:
    async def scenario(session: Session) -> None:
        rewinding, _, _ = await session.asked()
        await session.delivery.close()
        with pytest.raises(DeliveryEndedError) as raised:
            await rewinding
        assert isinstance(raised.value.cause, HoldDroppedError)
        assert str(raised.value) == RELAY_CLOSED
        assert session.sandbox.execs == []

    run(scenario)
