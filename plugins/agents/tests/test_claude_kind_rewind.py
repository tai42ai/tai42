"""The rewind on the holder's side: the engine's answer, what its end left, and the ends that are not its own."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from tai42_contract.agent_kinds import RewindResult
from tai42_contract.sandbox import ExecResult, SandboxExecTimeoutError

from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE
from tai42_agents.claude_code.engine.protocol import AttachFrame, FatalFrame, FrameError, RewindResultFrame, UpFrame
from tai42_agents.claude_code.kind.delivery import (
    ENGINE_ENDED,
    RELAY_CLOSED,
    DeliveryEndedError,
    HoldDroppedError,
    RelayFailedError,
)
from tai42_agents.claude_code.kind.relay import RelaySettings
from tai42_agents.claude_code.kind.rewind import RewindRefusedError, rewind_conversation

from . import _kind_engine
from ._kind_engine import HELLO, Hold, read, send
from ._session_runtime_fake import (
    SESSION_HOME,
    ExecCall,
    FakeExecHandle,
    FakeSessionRuntime,
    FakeSessionSandbox,
    exited,
)
from ._waits import DEADLINE_SECONDS, let_run

pytestmark = pytest.mark.usefixtures("claude_deployment")

SETTINGS = RelaySettings(frame_max_bytes=10_000, exec_output_bytes=50_000, exec_timeout_seconds=60)
ATTACH = AttachFrame(acknowledged=None, turn=None, asks=[], held=[])
STATE_ARGV = ["python3", "-m", "engine.tai_engine", "rewind-state", "3"]
STATE_COMMAND = " ".join(STATE_ARGV)
UNREAD = "the engine ended during the rewind to turn 3 and its home could not be read: {}; rewind again"


def run(scenario: Callable[[Hold], Coroutine[Any, Any, None]]) -> None:
    _kind_engine.run(FakeSessionRuntime(), scenario)


async def opened(hold: Hold) -> FakeExecHandle:
    opening = asyncio.create_task(hold.delivery.open(ATTACH, SETTINGS, home=SESSION_HOME))
    handle = await hold.relay(HELLO)
    await opening
    assert (await read(handle))["type"] == "attach"
    return handle


async def asked(hold: Hold) -> tuple[asyncio.Task[RewindResult], FakeExecHandle, dict[str, Any]]:
    """A rewind to before turn 3 that waits, the relay it was sent on, and its frame."""
    handle = await opened(hold)
    rewinding = asyncio.create_task(rewind(hold))
    return rewinding, handle, await read(handle)


async def rewind(hold: Hold) -> RewindResult:
    return await asyncio.wait_for(
        rewind_conversation(hold.runtime, hold.delivery, hold.session_home, 3), DEADLINE_SECONDS
    )


async def end_engine(hold: Hold, handle: FakeExecHandle, *frames: UpFrame) -> None:
    send(handle, *frames)
    handle.exit(0)
    await hold.refuse()


def printed(stdout: str) -> Callable[[ExecCall], ExecResult]:
    return lambda call: ExecResult(exit_code=0, stdout=stdout, stderr="")


def states_read(hold: Hold) -> list[ExecCall]:
    return [call for call in hold.sandbox.execs if call.argv == STATE_ARGV]


# --- The engine's answer --------------------------------------------------------------------


@pytest.mark.parametrize("files_restored", [True, False])
def test_the_engines_result_is_the_rewinds(files_restored: bool) -> None:
    async def scenario(hold: Hold) -> None:
        rewinding, handle, frame = await asked(hold)
        assert (frame["type"], frame["turn"]) == ("rewind", 3)
        send(handle, RewindResultFrame(id=frame["id"], files_restored=files_restored))
        assert await rewinding == RewindResult(files_restored=files_restored)
        assert states_read(hold) == []

    run(scenario)


def test_the_engines_refusal_is_raised_with_its_text() -> None:
    refusal = "the engine is running a turn of its own: rewind once it ends"

    async def scenario(hold: Hold) -> None:
        rewinding, handle, frame = await asked(hold)
        error = FrameError(code="rewind_refused", message=refusal)
        send(handle, RewindResultFrame(id=frame["id"], error=error))
        with pytest.raises(RewindRefusedError) as raised:
            await rewinding
        assert str(raised.value) == refusal
        assert states_read(hold) == []

    run(scenario)


def test_a_rewind_whose_relay_ended_is_sent_again_on_the_next() -> None:
    async def scenario(hold: Hold) -> None:
        rewinding, first, frame = await asked(hold)
        first.exit(0)
        second = await hold.relay(HELLO)
        assert (await read(second))["type"] == "attach"
        assert await read(second) == frame
        send(second, RewindResultFrame(id=frame["id"], files_restored=True))
        assert await rewinding == RewindResult(files_restored=True)

    run(scenario)


# --- The engine's end inside the rewind -----------------------------------------------------


@pytest.mark.parametrize(("state", "files_restored"), [("done true\n", True), ("done false\n", False)])
def test_a_rewind_done_before_the_engines_end_gives_its_result(state: str, files_restored: bool) -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = printed(state)
        rewinding, handle, _ = await asked(hold)
        await end_engine(hold, handle)
        assert await rewinding == RewindResult(files_restored=files_restored)
        assert states_read(hold) == [
            ExecCall(
                argv=STATE_ARGV,
                cwd=f"{SESSION_HOME}/.tai42",
                env={WORKSPACE_VARIABLE: FakeSessionSandbox.root},
                stdin=None,
                timeout_seconds=60,
            )
        ]
        assert hold.reports == [("engine_gone", ENGINE_ENDED)]
        assert hold.runtime.failures == []

    run(scenario)


def test_the_home_the_hold_read_is_the_one_the_engines_end_is_read_in() -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = printed("done true\n")
        await hold.session_home.read(hold.sandbox, timeout_seconds=60)
        rewinding, handle, _ = await asked(hold)
        await end_engine(hold, handle)
        assert await rewinding == RewindResult(files_restored=True)
        assert hold.sandbox.home_reads == 1

    run(scenario)


async def refusal_at_the_end(hold: Hold, *last_frames: UpFrame) -> str:
    rewinding, handle, _ = await asked(hold)
    await end_engine(hold, handle, *last_frames)
    with pytest.raises(RewindRefusedError) as raised:
        await rewinding
    assert len(states_read(hold)) == 1
    assert hold.runtime.failures == []
    return str(raised.value)


def test_a_rewind_left_unfinished_says_that_the_files_and_the_conversation_may_have_moved() -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = printed("pending\n")
        assert await refusal_at_the_end(hold) == (
            "the engine ended during the rewind to turn 3; the files may be restored to its point already and the "
            "conversation may be cut already: rewind again to finish it"
        )

    run(scenario)


@pytest.mark.parametrize(
    ("last_frames", "text"),
    [((), ENGINE_ENDED), ((FatalFrame(message="OSError: no space"),), "OSError: no space")],
)
def test_a_rewind_not_begun_is_refused_with_the_engines_end(last_frames: tuple[UpFrame, ...], text: str) -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = printed("none\n")
        assert await refusal_at_the_end(hold, *last_frames) == text

    run(scenario)


def _past_its_deadline(call: ExecCall) -> ExecResult:
    raise SandboxExecTimeoutError(timeout_seconds=7, stdout_len=0, stderr_len=0)


@pytest.mark.parametrize(
    ("end", "failure"),
    [
        (
            lambda call: exited(1, "ValueError: not a record\n"),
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
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = lambda call: end(call) if call.argv == STATE_ARGV else exited(0)
        assert await refusal_at_the_end(hold) == UNREAD.format(failure)

    run(scenario)


def test_an_engine_that_ended_before_the_rewind_is_read_as_one_that_ended_inside_it() -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = printed("none\n")
        await end_engine(hold, await opened(hold))
        await asyncio.wait_for(hold.delivery.wait_end(), DEADLINE_SECONDS)
        with pytest.raises(RewindRefusedError) as raised:
            await rewind(hold)
        assert str(raised.value) == ENGINE_ENDED
        # The next engine is sent no rewind that was refused.
        handle = await opened(hold)
        await let_run(1)
        assert handle.written.empty()

    run(scenario)


def test_a_rewind_with_no_engine_started_raises() -> None:
    async def scenario(hold: Hold) -> None:
        with pytest.raises(RuntimeError, match=r"^a rewind before the session's engine was started$"):
            await rewind(hold)

    run(scenario)


# --- The relays' end that is not the engine's -----------------------------------------------


def test_a_rewind_whose_relays_failed_inside_it_says_what_may_have_moved_and_what_finishes_it() -> None:
    async def scenario(hold: Hold) -> None:
        rewinding, handle, _ = await asked(hold)
        handle.send(b"no frame\n")
        with pytest.raises(RewindRefusedError) as raised:
            await rewinding
        [(code, fault)] = hold.reports
        assert code == "engine_protocol"
        assert str(raised.value) == (
            f"the end of the rewind to turn 3 is not known: {fault}; the files may be restored to its point already "
            "and the conversation may be cut already: rewind again to finish it"
        )
        assert states_read(hold) == []

    run(scenario)


def test_a_rewind_whose_relays_failed_before_it_is_refused_with_their_end_alone() -> None:
    async def scenario(hold: Hold) -> None:
        (await opened(hold)).send(b"no frame\n")
        await asyncio.wait_for(hold.delivery.wait_end(), DEADLINE_SECONDS)
        with pytest.raises(DeliveryEndedError) as raised:
            await rewind(hold)
        assert isinstance(raised.value.cause, RelayFailedError)
        assert "may" not in str(raised.value)

    run(scenario)


def test_the_holds_end_ends_the_wait() -> None:
    async def scenario(hold: Hold) -> None:
        rewinding, _, _ = await asked(hold)
        await hold.delivery.close()
        with pytest.raises(DeliveryEndedError) as raised:
            await rewinding
        assert isinstance(raised.value.cause, HoldDroppedError)
        assert str(raised.value) == RELAY_CLOSED
        assert states_read(hold) == []

    run(scenario)
