"""The engine's start and the take-over's attach on the holder's side: each way they return, fail and raise."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, AcknowledgedAsk, AcknowledgedTurn, RuntimeRefused
from tai42_contract.sandbox import ExecResult, SandboxError, SandboxExecTimeoutError
from tai42_kit.model_replay_settings import model_replay_settings

from tai42_agents.claude_code.composition import compose_options
from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE
from tai42_agents.claude_code.engine.protocol import FatalFrame, HelloFrame
from tai42_agents.claude_code.kind.delivery import ENGINE_ENDED
from tai42_agents.claude_code.kind.home import SessionCommandError
from tai42_agents.claude_code.kind.life import attach_engine, rejoin_engine, relay_settings, start_engine
from tai42_agents.claude_code.kind.relay import RelaySettings
from tai42_agents.claude_code.settings import claude_code_settings
from tai42_agents.claude_code.template import ClaudeCodeKindSettings

from ._kind_engine import HELLO, LOOK, REFUSED, Hold, read, run, send
from ._session_runtime_fake import (
    HOME_READ,
    SESSION_HOME,
    ExecCall,
    FakeSessionRuntime,
    FakeSessionSandbox,
    agent_template,
    exited,
)

EMPTY_ATTACH = {"type": "attach", "acknowledged": None, "turn": None, "asks": [], "held": []}
REPLAY_TEXT = (
    "the claude_code kind calls its vendor from inside the session, so its model calls cannot be recorded or "
    "replayed, and MODEL_REPLAY_MODE is {mode}: run the server with MODEL_REPLAY_MODE=off"
)
START = ["python3", "-m", "engine.tai_engine", "start"]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch):
    for name, value in {
        "BASE_IMAGE": "registry.example/claude@sha256:" + "a" * 64,
        "EXEC_TIMEOUT_SECONDS": "7",
        "TURN_TIMEOUT_SECONDS": "90",
        "LOCK_WAIT_INTERVAL_SECONDS": "0.5",
        "FRAME_MAX_BYTES": "10000",
        "EXEC_OUTPUT_BYTES": "50000",
        "LOG_TAIL_LINES": "3",
    }.items():
        monkeypatch.setenv(f"TAI_AGENTS_CLAUDE_{name}", value)
    claude_code_settings.cache_clear()
    yield
    claude_code_settings.cache_clear()


@pytest.fixture
def short_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS", "1")
    claude_code_settings.cache_clear()


@pytest.fixture(
    params=[
        ("record", "/recordings", REPLAY_TEXT.format(mode="record")),
        ("replay", "/recordings", REPLAY_TEXT.format(mode="replay")),
        (
            "replay",
            None,
            "the MODEL_REPLAY_ settings do not hold: "
            "Value error, MODEL_REPLAY_MODE=replay needs MODEL_REPLAY_DIR, the recordings directory",
        ),
    ]
)
def replay_refusal(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """A server whose replay mode is on, its recordings directory set or not; the text a person is told."""
    mode, directory, text = request.param
    monkeypatch.setenv("MODEL_REPLAY_MODE", mode)
    if directory is None:
        monkeypatch.delenv("MODEL_REPLAY_DIR", raising=False)
    else:
        monkeypatch.setenv("MODEL_REPLAY_DIR", directory)
    model_replay_settings.cache_clear()
    yield text
    model_replay_settings.cache_clear()


def failing(step: Callable[[ExecCall], bool], end: ExecResult | SandboxError) -> Callable[[ExecCall], ExecResult]:
    """Every exec ends well but the one ``step`` names."""

    def on_exec(call: ExecCall) -> ExecResult:
        if not step(call):
            return exited(0)
        if isinstance(end, SandboxError):
            raise end
        return end

    return on_exec


def is_start(call: ExecCall) -> bool:
    return call.argv == START


def is_write(call: ExecCall) -> bool:
    return call.argv[0] == "sh" and call.stdin is not None


def is_look(call: ExecCall) -> bool:
    return call.argv == LOOK


def timed_out() -> SandboxExecTimeoutError:
    return SandboxExecTimeoutError(timeout_seconds=7, stdout_len=0, stderr_len=0)


# --- The start ------------------------------------------------------------------------------


def test_the_relays_bounds_are_the_deployments() -> None:
    assert relay_settings() == RelaySettings(frame_max_bytes=10000, exec_output_bytes=50000, exec_timeout_seconds=7)


def test_an_engine_that_answers_is_joined_and_nothing_is_written() -> None:
    async def scenario(hold: Hold) -> None:
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        assert await read(await hold.relay(HELLO)) == EMPTY_ATTACH
        await starting
        read_home, look = hold.sandbox.execs
        assert read_home.argv == HOME_READ
        assert (look.argv, look.cwd, look.env, look.timeout_seconds) == (LOOK, None, {}, 7)
        assert hold.delivery.is_open
        await start_engine(hold.runtime, hold.delivery, hold.session_home)
        assert hold.sandbox.started.empty()
        assert hold.runtime.failures == []

    run(FakeSessionRuntime(), scenario)


@pytest.mark.parametrize("scrubs", [True, False])
@pytest.mark.parametrize("terminal", [True, False])
def test_a_start_writes_the_code_runs_the_daemon_and_joins_it(scrubs: bool, terminal: bool) -> None:
    template = agent_template(kind_settings={"model": "m", "remote_control": {"enabled": terminal}})

    async def scenario(hold: Hold) -> None:
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        await hold.refuse()
        assert await read(await hold.relay(HELLO)) == EMPTY_ATTACH
        await starting
        read_home, look, write, start, look_again = hold.sandbox.execs
        assert read_home.argv == HOME_READ
        assert look.argv == look_again.argv == LOOK
        assert write.argv[2] == ("mkdir -p /session/home/.tai42/engine && tar -x -C /session/home/.tai42/engine")
        assert write.timeout_seconds == 7
        assert (start.argv, start.cwd, start.env) == (
            START,
            "/session/home/.tai42",
            {WORKSPACE_VARIABLE: FakeSessionSandbox.root},
        )
        assert start.timeout_seconds == 7
        length, body = (start.stdin or b"").split(b"\n", 1)
        assert int(length) == len(body)
        assert json.loads(body) == {
            "v": 2,
            "type": "start",
            "options": compose_options(
                ClaudeCodeKindSettings.of_stored(template.kind_settings), template.kind_folders, home=SESSION_HOME
            ),
            "frame_max_bytes": 10000,
            "scrub_transcript": scrubs,
            "log_tail_lines": 3,
            "lock_wait_interval_seconds": 0.5,
            "event_result_max_bytes": 123,
            "turn_timeout_seconds": 90,
            "exec_timeout_seconds": 7,
            "remote_control": "session-1" if terminal else None,
        }
        assert hold.delivery.is_open
        assert hold.runtime.failures == []

    sandbox = FakeSessionSandbox(scrub_transcript=scrubs)
    run(FakeSessionRuntime(sandbox, template=template, event_result_max_bytes=123), scenario)


@pytest.mark.parametrize("own", [30, 7200])
def test_a_start_carries_the_template_s_own_turn_timeout_below_or_above_the_deployment_s(own: int) -> None:
    async def scenario(hold: Hold) -> None:
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        await hold.refuse()
        await hold.relay(HELLO)
        await starting
        (start,) = [call for call in hold.sandbox.execs if is_start(call)]
        assert json.loads((start.stdin or b"").split(b"\n", 1)[1])["turn_timeout_seconds"] == own

    run(FakeSessionRuntime(template=agent_template(kind_settings={"turn_timeout_seconds": own})), scenario)


def test_an_engine_whose_hello_cannot_be_read_is_started_anew(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario(hold: Hold) -> None:
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        (await hold.relay()).send(b"not a frame\n")
        await hold.relay(HELLO)
        await starting
        assert [call.argv for call in hold.sandbox.execs][3:] == [START, LOOK]
        assert hold.runtime.failures == []

    with caplog.at_level(logging.WARNING):
        run(FakeSessionRuntime(), scenario)
    [record] = [record for record in caplog.records if record.name.endswith("kind.life")]
    assert record.getMessage().startswith("session session-1: the engine is started, the one asked gave no hello: ")
    assert "not a frame" in record.getMessage()


def test_a_home_with_no_socket_is_started_on_without_a_relay_to_it() -> None:
    async def scenario(hold: Hold) -> None:
        # The engine's start makes its socket.
        hold.sandbox.on_exec = lambda call: exited(
            1 if is_look(call) and not any(is_start(made) for made in hold.sandbox.execs) else 0
        )
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        await hold.relay(HELLO)
        await starting
        assert [call.argv for call in hold.sandbox.execs][3:] == [START, LOOK]
        assert hold.sandbox.started.empty()
        assert hold.runtime.failures == []

    run(FakeSessionRuntime(), scenario)


@pytest.mark.usefixtures("short_deadline")
def test_a_silent_engine_is_waited_for_no_longer_than_a_command() -> None:
    async def scenario(hold: Hold) -> None:
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        silent = [await hold.relay(), await hold.relay()]
        await starting
        assert [relay.killed for relay in silent] == [True, True]
        assert hold.runtime.failures == [("engine_protocol", "the engine gave no hello: nothing within 1 seconds")]

    run(FakeSessionRuntime(), scenario)


@pytest.mark.parametrize(
    ("step", "end", "failure"),
    [
        (
            is_write,
            exited(2, "tar: no space left\n"),
            (
                "home_write_failed",
                "sh -c 'mkdir -p /session/home/.tai42/engine && tar -x -C /session/home/.tai42/engine' failed (2): "
                "tar: no space left",
            ),
        ),
        (
            is_write,
            timed_out(),
            ("home_write_failed", "sandbox exec exceeded its 7s timeout (stdout 0 bytes, stderr 0 bytes)"),
        ),
        (is_start, exited(1, "OSError: it broke\n"), ("engine_start_failed", "OSError: it broke")),
        (is_start, exited(137, ""), ("engine_start_failed", "the engine's start ended (137) and gave no cause")),
        (is_start, timed_out(), ("engine_start_failed", "the engine's start did not end within 7 seconds")),
        (is_start, SandboxError("the host is gone"), ("engine_start_failed", "the host is gone")),
    ],
)
def test_a_start_that_fails_is_handed_to_the_platform_and_returns(
    step: Callable[[ExecCall], bool], end: ExecResult | SandboxError, failure: tuple[str, str]
) -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = failing(step, end)
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        await hold.refuse()
        await starting
        assert hold.runtime.failures == [failure]
        assert not hold.delivery.is_open
        assert hold.sandbox.started.empty()

    run(FakeSessionRuntime(), scenario)


@pytest.mark.parametrize(
    ("frames", "message"),
    [([], ENGINE_ENDED), ([FatalFrame(message="RuntimeError: it broke")], "RuntimeError: it broke")],
)
def test_an_engine_that_ends_before_its_hello_is_the_starts_failure(frames: list[FatalFrame], message: str) -> None:
    async def scenario(hold: Hold) -> None:
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        await hold.refuse()
        (await hold.relay(*frames)).exit(REFUSED)
        await starting
        assert hold.runtime.failures == [("engine_start_failed", message)]
        assert hold.reports == []

    run(FakeSessionRuntime(), scenario)


def test_a_started_engine_whose_hello_cannot_be_read_is_the_protocols_failure() -> None:
    async def scenario(hold: Hold) -> None:
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        await hold.refuse()
        (await hold.relay()).send(b"not a frame\n")
        await starting
        [(code, message)] = hold.runtime.failures
        assert code == "engine_protocol"
        assert "not a frame" in message

    run(FakeSessionRuntime(), scenario)


@pytest.mark.parametrize("was_up", [True, False])
def test_an_engine_of_another_sdk_is_refused_and_left(was_up: bool) -> None:
    async def scenario(hold: Hold) -> None:
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        if not was_up:
            await hold.refuse()
        relay = await hold.relay(HelloFrame(engine_id="life", sdk_version="0.1.0", state="idle", unanswered=[]))
        await starting
        assert hold.runtime.failures == [
            (
                "engine_version_mismatch",
                "the engine's claude-agent-sdk 0.1.0 is not the kind's pin 0.2.187: "
                "install the pin where the engine runs",
            )
        ]
        assert relay.killed
        assert not hold.delivery.is_open
        assert hold.reports == []

    run(FakeSessionRuntime(), scenario)


def test_no_engine_is_started_or_joined_under_model_replay(replay_refusal: str) -> None:
    async def scenario(hold: Hold) -> None:
        await start_engine(hold.runtime, hold.delivery, hold.session_home)
        assert hold.runtime.failures == [("engine_start_failed", replay_refusal)]
        assert hold.sandbox.execs == []
        assert hold.sandbox.started.empty()

    run(FakeSessionRuntime(), scenario)


def test_a_failure_the_platform_refuses_is_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refuse(self: FakeSessionRuntime, code: str, message: str) -> None:
        raise RuntimeError("the hold ended")

    monkeypatch.setattr(FakeSessionRuntime, "fail", _refuse)

    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = failing(is_start, exited(1, "no"))
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        await hold.refuse()
        with pytest.raises(RuntimeError, match=r"^the hold ended$"):
            await starting

    run(FakeSessionRuntime(), scenario)


def test_a_session_with_no_compute_up_is_refused_by_both() -> None:
    async def scenario(hold: Hold) -> None:
        hold.runtime.compute = None
        with pytest.raises(RuntimeRefused, match=r"^session session-1 has no compute up$"):
            await start_engine(hold.runtime, hold.delivery, hold.session_home)
        with pytest.raises(RuntimeRefused, match=r"^session session-1 has no compute up$"):
            await attach_engine(hold.runtime, hold.delivery, hold.session_home, Acknowledged(frame_id=None, turn=None))
        assert hold.runtime.failures == []

    run(FakeSessionRuntime(), scenario)


# --- The attach -----------------------------------------------------------------------------


def mid_turn(turn: int) -> HelloFrame:
    return HelloFrame(engine_id="life", sdk_version="0.1.0", state="mid_turn", turn=turn, unanswered=[])


ON_TURN_4 = Acknowledged(
    frame_id="life/9",
    turn=AcknowledgedTurn(turn=4, frame_id="life/2"),
    asks=[AcknowledgedAsk(ask_id="ask-1", frame_id="life/7", turn=4)],
)
ATTACH_ON_TURN_4 = {
    "type": "attach",
    "acknowledged": "life/9",
    "turn": {"turn": 4, "frame_id": "life/2"},
    "asks": [{"frame_id": "life/7", "ask_id": "ask-1"}],
    "held": [],
}
BETWEEN_TURNS = Acknowledged(frame_id=None, turn=None)


@pytest.mark.parametrize(
    ("acknowledged", "hello", "found"),
    [
        (ON_TURN_4, mid_turn(4), ("mid_turn", None)),
        (ON_TURN_4, mid_turn(3), ("idle", 3)),
        (ON_TURN_4, HELLO, ("idle", None)),
        (BETWEEN_TURNS, HELLO, ("idle", None)),
        (BETWEEN_TURNS, mid_turn(3), ("idle", 3)),
    ],
)
def test_the_engine_is_mid_turn_where_it_runs_the_logs_turn_and_any_other_it_runs_is_named(
    acknowledged: Acknowledged, hello: HelloFrame, found: tuple[str, int | None]
) -> None:
    async def scenario(hold: Hold) -> None:
        attaching = asyncio.create_task(attach_engine(hold.runtime, hold.delivery, hold.session_home, acknowledged))
        await hold.relay(hello)
        assert await attaching == found
        assert hold.delivery.is_open
        assert hold.runtime.failures == []

    run(FakeSessionRuntime(), scenario)


def test_the_engine_is_told_what_the_log_holds() -> None:
    sent: list[dict[str, Any]] = []

    async def scenario(hold: Hold) -> None:
        for acknowledged in (ON_TURN_4, BETWEEN_TURNS):
            attaching = asyncio.create_task(attach_engine(hold.runtime, hold.delivery, hold.session_home, acknowledged))
            relay = await hold.relay()
            sent.append(await read(relay))
            send(relay, HELLO)
            await attaching
            await hold.delivery.close()

    run(FakeSessionRuntime(), scenario)
    assert sent == [ATTACH_ON_TURN_4, EMPTY_ATTACH]


def test_an_engine_joined_again_and_one_found_up_are_told_what_the_log_holds() -> None:
    async def scenario(hold: Hold) -> None:
        hold.runtime.logged = ON_TURN_4
        for join in (rejoin_engine, start_engine):
            joining = asyncio.create_task(join(hold.runtime, hold.delivery, hold.session_home))
            relay = await hold.relay()
            assert await read(relay) == ATTACH_ON_TURN_4
            send(relay, HELLO)
            await joining
            await hold.delivery.close()

    run(FakeSessionRuntime(), scenario)


def test_an_engine_just_started_is_told_nothing_of_what_the_log_holds() -> None:
    async def scenario(hold: Hold) -> None:
        hold.runtime.logged = ON_TURN_4
        starting = asyncio.create_task(start_engine(hold.runtime, hold.delivery, hold.session_home))
        await hold.refuse()
        assert await read(await hold.relay(HELLO)) == EMPTY_ATTACH
        await starting

    run(FakeSessionRuntime(), scenario)


def test_a_refused_join_is_gone() -> None:
    async def scenario(hold: Hold) -> None:
        attaching = asyncio.create_task(attach_engine(hold.runtime, hold.delivery, hold.session_home, ON_TURN_4))
        await hold.refuse()
        assert await attaching == ("gone", None)
        assert hold.runtime.failures == []
        assert hold.reports == []
        assert [call.argv for call in hold.sandbox.execs] == [HOME_READ, LOOK]

    run(FakeSessionRuntime(), scenario)


@pytest.mark.parametrize("hello", [mid_turn(4), HELLO])
def test_an_engine_up_under_model_replay_is_left_and_fails_the_session(hello: HelloFrame, replay_refusal: str) -> None:
    async def scenario(hold: Hold) -> None:
        attaching = asyncio.create_task(attach_engine(hold.runtime, hold.delivery, hold.session_home, ON_TURN_4))
        relay = await hold.relay(hello)
        assert await attaching == ("idle", None)
        assert hold.runtime.failures == [("engine_start_failed", replay_refusal)]
        assert relay.killed
        assert not hold.delivery.is_open
        assert hold.reports == []

    run(FakeSessionRuntime(), scenario)


@pytest.mark.usefixtures("replay_refusal")
def test_a_refused_join_is_gone_under_model_replay_too() -> None:
    async def scenario(hold: Hold) -> None:
        attaching = asyncio.create_task(attach_engine(hold.runtime, hold.delivery, hold.session_home, ON_TURN_4))
        await hold.refuse()
        assert await attaching == ("gone", None)
        assert hold.runtime.failures == []

    run(FakeSessionRuntime(), scenario)


def test_a_home_with_no_socket_is_gone() -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = failing(is_look, exited(1, ""))
        assert await attach_engine(hold.runtime, hold.delivery, hold.session_home, ON_TURN_4) == ("gone", None)
        assert hold.sandbox.started.empty()
        assert hold.runtime.failures == []

    run(FakeSessionRuntime(), scenario)


def test_a_socket_that_cannot_be_looked_for_fails_the_session() -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.on_exec = failing(is_look, SandboxError("the host is gone"))
        assert await attach_engine(hold.runtime, hold.delivery, hold.session_home, ON_TURN_4) == ("idle", None)
        message = "the engine's socket could not be looked for: the host is gone"
        assert hold.runtime.failures == [("engine_protocol", message)]

    run(FakeSessionRuntime(), scenario)


def test_a_home_that_cannot_be_read_at_an_attach_fails_the_session() -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.home_error = SandboxError("the host is gone")
        assert await attach_engine(hold.runtime, hold.delivery, hold.session_home, ON_TURN_4) == ("idle", None)
        message = "the session's home could not be read: the host is gone"
        assert hold.runtime.failures == [("engine_protocol", message)]
        assert [call.argv for call in hold.sandbox.execs] == [HOME_READ]
        assert hold.sandbox.started.empty()

    run(FakeSessionRuntime(), scenario)


@pytest.mark.usefixtures("short_deadline")
@pytest.mark.parametrize("said", [b"not a frame\n", None])
def test_an_attach_with_no_hello_to_read_fails_the_session(said: bytes | None) -> None:
    async def scenario(hold: Hold) -> None:
        attaching = asyncio.create_task(attach_engine(hold.runtime, hold.delivery, hold.session_home, ON_TURN_4))
        relay = await hold.relay()
        if said is not None:
            relay.send(said)
        assert await attaching == ("idle", None)
        [(code, message)] = hold.runtime.failures
        assert code == "engine_protocol"
        assert ("the engine gave no hello: nothing within 1 seconds" if said is None else "not a frame") in message
        assert not hold.delivery.is_open

    run(FakeSessionRuntime(), scenario)


def test_a_start_in_a_session_whose_exec_holds_no_home_fails_with_that_cause() -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.home = None
        await start_engine(hold.runtime, hold.delivery, hold.session_home)
        assert hold.runtime.failures == [("engine_start_failed", "the session's exec holds no HOME")]
        assert [call.argv for call in hold.sandbox.execs] == [HOME_READ]
        assert hold.sandbox.started.empty()

    run(FakeSessionRuntime(), scenario)


def test_an_attach_in_a_session_whose_exec_holds_no_home_raises_that_cause() -> None:
    async def scenario(hold: Hold) -> None:
        hold.sandbox.home = ""
        with pytest.raises(SessionCommandError, match=r"^the session's exec holds no HOME$"):
            await attach_engine(hold.runtime, hold.delivery, hold.session_home, Acknowledged(frame_id=None, turn=None))
        assert [call.argv for call in hold.sandbox.execs] == [HOME_READ]
        assert hold.sandbox.started.empty()

    run(FakeSessionRuntime(), scenario)
