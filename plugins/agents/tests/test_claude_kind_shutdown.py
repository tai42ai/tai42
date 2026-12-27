"""The engine's shutdown on the holder's side: each way it ends, and the one text of what stays undone."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from tai42_contract.agent_kinds import Acknowledged
from tai42_contract.sandbox import ExecResult, SandboxError, SandboxExecTimeoutError
from tai42_kit.model_replay_settings import model_replay_settings

from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE
from tai42_agents.claude_code.engine.protocol import (
    EngineEvent,
    EventFrame,
    FatalFrame,
    FrameError,
    ShutdownResultFrame,
    UpFrame,
)
from tai42_agents.claude_code.kind.delivery import RELAY_KILLED
from tai42_agents.claude_code.kind.life import start_engine
from tai42_agents.claude_code.kind.shutdown import shut_down_engine
from tai42_agents.claude_code.settings import claude_code_settings

from ._kind_engine import HELLO, LOOK, REFUSED, Hold, read, run, send
from ._session_runtime_fake import (
    HOME_READ,
    SESSION_HOME,
    ExecCall,
    FakeExecHandle,
    FakeSessionRuntime,
    FakeSessionSandbox,
    exited,
)
from ._waits import DEADLINE_SECONDS, let_run

REWRITE = FrameError(code="transcript_redaction_failed", message="OSError: full at /home/sandbox/.claude/a")
REMOVAL = FrameError(code="credential_removal_failed", message="PermissionError: no at /home/sandbox/.tai42/creds/K")
REWRITE_TEXT = (
    "transcript rewrite failed: OSError: full at /home/sandbox/.claude/a; "
    "its kept transcript may hold unredacted values"
)
REMOVAL_TEXT = (
    "credential files not removed: PermissionError: no at /home/sandbox/.tai42/creds/K; "
    "the engine's credential values stay on the session's home disk"
)
VALUES = "; the engine's credential values may stay on the session's home disk"
TRANSCRIPT = "; its kept transcript may hold unredacted values"
DEADLINE = "the engine did not exit within 1 seconds; it ends with the compute"
WRITE = "sh -c 'mkdir -p /session/home/.tai42/engine && tar -x -C /session/home/.tai42/engine' failed (1): no space"
SETTLE = ["python3", "-m", "engine.tai_engine", "settle"]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_BASE_IMAGE", "registry.example/claude@sha256:" + "a" * 64)
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS", "1")
    claude_code_settings.cache_clear()
    yield
    claude_code_settings.cache_clear()


def runtime(*, scrubs: bool = False) -> FakeSessionRuntime:
    return FakeSessionRuntime(FakeSessionSandbox(scrub_transcript=scrubs))


async def started(hold: Hold) -> FakeExecHandle:
    starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
    relay = await hold.relay(HELLO)
    assert (await read(relay))["type"] == "attach"
    await starting
    return relay


async def asked(relay: FakeExecHandle) -> str:
    """The id of the shutdown the holder sent on ``relay``."""
    frame = await read(relay)
    assert frame["type"] == "shutdown"
    return frame["id"]


def result(frame_id: str, *errors: FrameError) -> ShutdownResultFrame:
    return (
        ShutdownResultFrame(id=frame_id, errors=list(errors)) if errors else ShutdownResultFrame(id=frame_id, ok=True)
    )


async def failure_of(hold: Hold) -> str | None:
    return (await shut_down_engine(hold.runtime, hold.delivery, hold.session_home)).failure


def nothing_reported(hold: Hold) -> bool:
    return hold.reports == [] and hold.runtime.failures == [] and not hold.delivery.is_open


# --- With the engine up ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("errors", "failure"),
    [
        ([], None),
        ([REWRITE], REWRITE_TEXT),
        ([REMOVAL], REMOVAL_TEXT),
        ([REWRITE, REMOVAL], f"{REWRITE_TEXT}; and {REMOVAL_TEXT}"),
        ([FrameError(code="new_step_failed", message="why")], "new_step_failed: why"),
    ],
)
def test_the_engine_ends_and_its_failures_are_the_result(errors: list[FrameError], failure: str | None) -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        ending = asyncio.create_task(failure_of(hold))
        send(relay, result(await asked(relay), *errors))
        await let_run(10)
        assert not ending.done()
        relay.exit(0)
        assert await ending == failure
        assert [call.argv for call in hold.sandbox.execs] == [HOME_READ, LOOK]
        assert nothing_reported(hold)

    run(runtime(scrubs=True), scenario)


@pytest.mark.parametrize(("scrubs", "clauses"), [(True, VALUES + TRANSCRIPT), (False, VALUES)])
def test_an_engine_that_does_not_answer_ends_with_the_compute(scrubs: bool, clauses: str) -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        assert await failure_of(hold) == f"{DEADLINE}{clauses}"
        assert relay.killed
        assert nothing_reported(hold)

    run(runtime(scrubs=scrubs), scenario)


@pytest.mark.parametrize(("errors", "failure"), [([], DEADLINE), ([REMOVAL], f"{REMOVAL_TEXT}; and {DEADLINE}")])
def test_an_engine_that_answers_and_does_not_exit_names_no_step_unknown(errors: list[FrameError], failure: str) -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        ending = asyncio.create_task(failure_of(hold))
        send(relay, result(await asked(relay), *errors))
        assert await ending == failure
        assert nothing_reported(hold)

    run(runtime(scrubs=True), scenario)


def test_an_engine_with_no_relay_to_it_is_joined_first() -> None:
    async def scenario(hold: Hold) -> None:
        ending = asyncio.create_task(failure_of(hold))
        relay = await hold.relay(HELLO)
        assert await read(relay) == {"type": "attach", "acknowledged": None, "turn": None, "asks": [], "held": []}
        send(relay, result(await asked(relay)))
        relay.exit(0)
        assert await ending is None
        assert [call.argv for call in hold.sandbox.execs] == [HOME_READ, LOOK]

    run(runtime(), scenario)


def test_an_engine_joined_to_end_it_is_told_what_the_log_holds() -> None:
    async def scenario(hold: Hold) -> None:
        hold.runtime.logged = Acknowledged(frame_id="life/9", turn=None)
        ending = asyncio.create_task(failure_of(hold))
        relay = await hold.relay(HELLO)
        assert (await read(relay))["acknowledged"] == "life/9"
        send(relay, result(await asked(relay)))
        relay.exit(0)
        assert await ending is None

    run(runtime(), scenario)


def test_an_engine_is_brought_down_under_model_replay_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_REPLAY_MODE", "replay")
    monkeypatch.setenv("MODEL_REPLAY_DIR", "/recordings")
    model_replay_settings.cache_clear()

    async def scenario(hold: Hold) -> None:
        ending = asyncio.create_task(failure_of(hold))
        relay = await hold.relay(HELLO)
        assert (await read(relay))["type"] == "attach"
        send(relay, result(await asked(relay)))
        relay.exit(0)
        assert await ending is None
        assert nothing_reported(hold)

    try:
        run(runtime(), scenario)
    finally:
        model_replay_settings.cache_clear()


def test_a_silent_engine_with_no_relay_to_it_is_the_deadline() -> None:
    async def scenario(hold: Hold) -> None:
        ending = asyncio.create_task(failure_of(hold))
        relay = await hold.relay()
        assert await ending == f"{DEADLINE}{VALUES}"
        assert relay.killed

    run(runtime(), scenario)


def test_a_relay_that_ends_before_the_answer_is_started_again() -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        ending = asyncio.create_task(failure_of(hold))
        frame_id = await asked(relay)
        relay.exit(0)
        again = await hold.relay(HELLO)
        assert (await read(again))["type"] == "attach"
        assert await asked(again) == frame_id
        send(again, result(frame_id))
        again.exit(0)
        assert await ending is None

    run(runtime(), scenario)


def test_what_cannot_be_read_is_the_results_and_not_the_platforms() -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        ending = asyncio.create_task(failure_of(hold))
        await asked(relay)
        relay.send(b"not a frame\n")
        failure = await ending
        assert failure is not None
        assert "not a frame" in failure
        assert failure.endswith(VALUES + TRANSCRIPT)
        assert nothing_reported(hold)

    run(runtime(scrubs=True), scenario)


def test_what_cannot_be_read_after_the_answer_leaves_no_step_unknown() -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        ending = asyncio.create_task(failure_of(hold))
        send(relay, result(await asked(relay), REMOVAL))
        relay.send(b"not a frame\n")
        failure = await ending
        assert failure is not None
        assert failure.startswith(f"{REMOVAL_TEXT}; and ")
        assert "not a frame" in failure
        assert "may" not in failure
        assert nothing_reported(hold)

    run(runtime(scrubs=True), scenario)


def test_a_hello_that_cannot_be_read_is_the_results() -> None:
    async def scenario(hold: Hold) -> None:
        ending = asyncio.create_task(failure_of(hold))
        (await hold.relay()).send(b"not a frame\n")
        failure = await ending
        assert failure is not None
        assert "not a frame" in failure
        assert failure.endswith(VALUES)
        assert nothing_reported(hold)

    run(runtime(), scenario)


def test_a_relay_the_sandbox_kills_is_the_results() -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        ending = asyncio.create_task(failure_of(hold))
        await asked(relay)
        relay.exit(137, output_truncated=True)
        assert await ending == f"{RELAY_KILLED}{VALUES}"
        assert hold.sandbox.started.empty()
        assert nothing_reported(hold)

    run(runtime(), scenario)


def test_an_act_that_raises_meanwhile_is_the_results() -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        hold.act_error = RuntimeError("the log took no event")
        ending = asyncio.create_task(failure_of(hold))
        await asked(relay)
        send(relay, EventFrame(seq=1, turn=1, event=EngineEvent(name="message.final", data={"text": "a"})))
        assert await ending == f"the log took no event{VALUES}"
        assert nothing_reported(hold)

    run(runtime(), scenario)


def test_the_relays_end_is_reported_again_after_a_shutdown() -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        ending = asyncio.create_task(failure_of(hold))
        send(relay, result(await asked(relay)))
        relay.exit(0)
        assert await ending is None
        (await started(hold)).exit(0)
        await hold.refuse()
        await asyncio.wait_for(hold.delivery.wait_end(), DEADLINE_SECONDS)
        await let_run(10)
        assert [name for name, _ in hold.reports] == ["engine_gone"]

    run(runtime(), scenario)


# --- With no engine up ----------------------------------------------------------------------


async def settled(hold: Hold) -> str | None:
    """The failure of a shutdown that finds no engine up."""
    ending = asyncio.create_task(failure_of(hold))
    await hold.refuse()
    return await ending


@pytest.mark.parametrize("last", [[], [FatalFrame(message="it broke")]])
def test_an_engine_that_ended_before_its_answer_is_settled(last: list[UpFrame]) -> None:
    async def scenario(hold: Hold) -> None:
        relay = await started(hold)
        ending = asyncio.create_task(failure_of(hold))
        await asked(relay)
        send(relay, *last)
        relay.exit(0)
        (await hold.relay()).exit(REFUSED)
        assert await ending is None
        assert [call.argv for call in hold.sandbox.execs][3:] == [SETTLE]
        assert nothing_reported(hold)

    run(runtime(), scenario)


def test_the_code_is_written_and_settle_run_at_every_call() -> None:
    async def scenario(hold: Hold) -> None:
        assert await settled(hold) is None
        read_home, look, write, settle = hold.sandbox.execs
        assert (read_home.argv, look.argv) == (HOME_READ, LOOK)
        assert write.argv[2] == ("mkdir -p /session/home/.tai42/engine && tar -x -C /session/home/.tai42/engine")
        assert (settle.argv, settle.cwd, settle.env) == (
            SETTLE,
            "/session/home/.tai42",
            {WORKSPACE_VARIABLE: FakeSessionSandbox.root},
        )
        assert (settle.stdin, settle.timeout_seconds) == (None, 1)
        assert await settled(hold) is None
        assert len(hold.sandbox.execs) == 7
        assert nothing_reported(hold)

    run(runtime(), scenario)


def test_a_home_no_engine_ever_ran_on_is_settled_without_a_relay() -> None:
    def no_socket(call: ExecCall) -> ExecResult:
        return exited(1 if call.argv == LOOK else 0)

    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = no_socket
        assert await failure_of(hold) is None
        assert [call.argv for call in hold.sandbox.execs][3:] == [SETTLE]
        assert hold.sandbox.started.empty()

    run(runtime(), scenario)


def playing(
    settle: ExecResult | SandboxError,
    *,
    write: ExecResult | SandboxError | None = None,
    owed: Callable[[ExecCall], ExecResult] | SandboxError | None = None,
) -> Callable[[ExecCall], ExecResult]:
    """The end of each exec of a shutdown with no engine up; ``owed`` ends the one that reads the home."""

    def on_exec(call: ExecCall) -> ExecResult:
        if call.argv == LOOK:
            end = exited(0)
        elif call.argv == SETTLE:
            end = settle
        elif call.stdin is not None:
            end = write or exited(0)
        else:
            assert owed is not None, "the home is read"
            end = owed if isinstance(owed, SandboxError) else owed(call)
        if isinstance(end, SandboxError):
            raise end
        return end

    return on_exec


@pytest.mark.parametrize(
    ("stderr", "failure"),
    [
        (f"{REWRITE.code} {REWRITE.message}\n", REWRITE_TEXT),
        (f"{REMOVAL.code} {REMOVAL.message}\n", REMOVAL_TEXT),
        (
            f"a warning\n{REWRITE.code} {REWRITE.message}\n{REMOVAL.code} {REMOVAL.message}\n",
            f"{REWRITE_TEXT}; and {REMOVAL_TEXT}",
        ),
        (
            f"{REMOVAL.code} OSError: no at /home/a\nb\n",
            "credential files not removed: OSError: no at /home/a\nb; "
            "the engine's credential values stay on the session's home disk",
        ),
    ],
)
def test_the_steps_settle_names_are_the_result(stderr: str, failure: str) -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = playing(exited(1, stderr))
        assert await settled(hold) == failure
        assert nothing_reported(hold)

    run(runtime(), scenario)


def home_reader(home: Path) -> Callable[[ExecCall], ExecResult]:
    """Runs the exec that reads the home as a real process over ``home``."""

    def read_home(call: ExecCall) -> ExecResult:
        assert (call.cwd, call.env, call.timeout_seconds) == (None, {}, 1)
        argv = [word.replace(SESSION_HOME, str(home)) for word in call.argv]
        done = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=DEADLINE_SECONDS)
        return ExecResult(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)

    return read_home


@pytest.mark.parametrize(
    ("settle", "write", "cause"),
    [
        (exited(0), exited(1, "no space"), WRITE),
        (exited(0), SandboxError("the write's deadline"), "the write's deadline"),
        (
            SandboxExecTimeoutError(timeout_seconds=1, stdout_len=0, stderr_len=0),
            None,
            "the engine's shutdown did not end within 1 seconds",
        ),
        (SandboxError("the host is gone"), None, "the host is gone"),
        (exited(127, "sh: python3: not found\n"), None, "the engine's shutdown failed (127): sh: python3: not found"),
    ],
)
@pytest.mark.parametrize(
    ("files", "clauses"),
    [
        ([], ""),
        (["placed-values"], TRANSCRIPT),
        (["creds/key-files/KEY"], VALUES),
        (["creds/KEY", "placed-values"], VALUES + TRANSCRIPT),
    ],
)
def test_where_settle_names_no_step_the_home_is_read(
    tmp_path: Path,
    settle: ExecResult | SandboxError,
    write: ExecResult | SandboxError | None,
    cause: str,
    files: list[str],
    clauses: str,
) -> None:
    for name in files:
        path = tmp_path / ".tai42" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("v")

    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = playing(settle, write=write, owed=home_reader(tmp_path))
        assert await settled(hold) == f"{cause}{clauses}"
        assert (SETTLE in [call.argv for call in hold.sandbox.execs]) is (write is None)
        assert nothing_reported(hold)

    run(runtime(), scenario)


def test_a_credentials_folder_with_no_file_holds_no_value(tmp_path: Path) -> None:
    (tmp_path / ".tai42" / "creds" / "key-files").mkdir(parents=True)

    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = playing(SandboxError("gone"), owed=home_reader(tmp_path))
        assert await settled(hold) == "gone"

    run(runtime(), scenario)


@pytest.mark.parametrize("closed", [".", ".tai42"])
def test_a_folder_that_cannot_be_searched_may_hold_both(tmp_path: Path, closed: str) -> None:
    home = tmp_path / "home"
    (home / ".tai42" / "creds").mkdir(parents=True)
    (home / ".tai42" / "creds" / "KEY").write_text("v")
    (home / ".tai42" / "placed-values").write_text("v")

    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = playing(SandboxError("gone"), owed=home_reader(home))
        assert await settled(hold) == f"gone{VALUES}{TRANSCRIPT}"

    (home / closed).chmod(0o600)
    try:
        run(runtime(), scenario)
    finally:
        (home / closed).chmod(0o700)


def unreadable(call: ExecCall) -> ExecResult:
    """What the reading prints where ``find`` cannot read the folder and the record stands."""
    return exited(1, "find: Permission denied")


@pytest.mark.parametrize("owed", [unreadable, SandboxError("the host is gone")])
def test_a_home_that_cannot_be_read_may_hold_both(owed: Callable[[ExecCall], ExecResult] | SandboxError) -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = playing(SandboxError("gone"), owed=owed)
        assert await settled(hold) == f"gone{VALUES}{TRANSCRIPT}"

    run(runtime(), scenario)


@pytest.mark.parametrize(("scrubs", "clauses"), [(True, VALUES + TRANSCRIPT), (False, VALUES)])
def test_a_session_whose_exec_holds_no_home_is_the_results(scrubs: bool, clauses: str) -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.home = None
        assert await failure_of(hold) == f"the session's exec holds no HOME{clauses}"
        assert [call.argv for call in hold.sandbox.execs] == [HOME_READ]
        assert hold.reports == []
        assert hold.runtime.failures == []

    run(runtime(scrubs=scrubs), scenario)
