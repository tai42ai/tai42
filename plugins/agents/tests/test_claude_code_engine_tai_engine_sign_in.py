"""The engine whole: the Claude sign-in a turn may wait on, and the owner's terminal on the Claude Code it starts."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tai42_kit.process_testing import process_has_ended

from tai42_agents.claude_code.engine import composition
from tai42_agents.claude_code.engine.protocol import (
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    EventFrame,
    FatalFrame,
    InterruptFrame,
    RewindFrame,
    RewindResultFrame,
    ShutdownFrame,
    ShutdownResultFrame,
    TurnDoneFrame,
)

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous, let_pass
from ._claude_login_process import (
    ADDRESS,
    FOREVER,
    PRINTS_ADDRESS,
    SIGNED_IN,
    SIGNED_OUT,
    read_record,
    write_claude_commands,
)
from ._claude_sdk_fake import UNREADABLE_LINE, Connected, Disconnected, Queried, Requested
from ._claude_turn_engine import turn_frame
from ._engine_conversation import Session
from ._engine_home import start_of
from ._engine_life import Holder, Life, a_first_turn, a_life, on_login
from ._session_home import enter_session_home
from ._waits import DEADLINE_SECONDS, until


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return enter_session_home(tmp_path, monkeypatch)


# --- The Claude sign-in ---------------------------------------------------------------------

ASKS_FOR_CODE = [PRINTS_ADDRESS, ["read"]]
CODE = AnswerFrame(id="code", ask_id="ask-1", outcome="answered", answer="the#code")


@pytest.fixture
def claude_auth(home: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Scripts what ``claude auth`` does, by its command."""
    directory = home / "bin"
    directory.mkdir()

    def script(*, status: list[list[Any]], login: list[list[Any]] | None = None) -> None:
        binary = write_claude_commands(directory, status=status, login=login or [["exit", 9]])
        monkeypatch.setattr(composition, "bundled_claude_path", lambda: binary)

    return script


def last_auth() -> dict[str, Any]:
    return read_record(Path("bin"))


async def a_signed_in_turn(life: Life, holder: Holder, number: int = 1) -> None:
    holder.send(on_login("login"), turn_frame(number))
    life.claude.play(frames.result(await life.next_message()))
    await holder.next(TurnDoneFrame, number)


async def answer_with_the_code(holder: Holder, turn: int, *, ask: int = 1) -> None:
    """Answer the ``ask``-th question, which is of ``turn``."""
    asked = await holder.next(AskFrame, ask)
    assert asked.turn == turn
    holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), CODE)


@asynchronous
async def test_a_stored_login_runs_the_turn_and_asks_nothing(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=start_of()) as (life, holder):
        await a_signed_in_turn(life, holder)
        assert last_auth()["arguments"] == ["auth", "status", "--json"]
        assert (await life.claude.next(Connected)).options.cli_path == str(Path.cwd() / "bin" / "claude")
        assert not any(isinstance(frame, AskFrame) for frame in holder.read)
        assert life.claude.requests == []


@asynchronous
async def test_a_turn_without_a_login_asks_for_the_code_and_then_runs(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_OUT, login=[*ASKS_FOR_CODE, ["exit", 0]])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        asked = await holder.next(AskFrame)
        assert (asked.turn, asked.answer_format) == (1, "text")
        assert isinstance(asked.question, str)
        assert f"Open {ADDRESS} in your browser" in asked.question
        assert life.claude.acts == []
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), CODE)
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame)
        assert last_auth()["read"] == ["the#code\n"]
        assert holder.events() == [(1, "message.final", "done")]


@pytest.mark.parametrize(("status", "command"), [(SIGNED_IN, "status"), (SIGNED_OUT, "login")])
def test_no_command_of_the_sign_in_has_a_placed_credential_in_its_environment(
    claude_auth: Callable[..., None], monkeypatch: pytest.MonkeyPatch, status: list[list[Any]], command: str
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    Path("creds").mkdir()
    Path("creds/ANTHROPIC_API_KEY").write_text("a-key")
    claude_auth(status=status, login=[*ASKS_FOR_CODE, ["exit", 0]])

    @asynchronous
    async def run() -> None:
        async with a_life(frame=start_of()) as (life, holder):
            holder.send(on_login("login"), turn_frame(1))
            if command == "login":
                await answer_with_the_code(holder, 1)
            await life.next_message()
            # What is placed is the environment of Claude Code's own start alone.
            assert life.clients[0].options.env["ANTHROPIC_API_KEY"] == "a-key"

    run()
    assert last_auth()["arguments"][:2] == ["auth", command]
    assert "HOME" in last_auth()["variables"]
    assert "ANTHROPIC_API_KEY" not in last_auth()["variables"]


@asynchronous
async def test_a_sign_in_that_fails_ends_the_turn_and_the_next_one_asks_again(
    claude_auth: Callable[..., None],
) -> None:
    claude_auth(status=SIGNED_OUT, login=[*ASKS_FOR_CODE, ["err", "Invalid code\n"], ["exit", 1]])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        asked = await holder.next(AskFrame)
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), CODE)
        await holder.next(TurnDoneFrame)
        failed = next(frame for frame in holder.read if isinstance(frame, EventFrame)).event
        assert failed.data == {
            "code": "login_failed",
            "message": "the sign-in process ended (1): Invalid code",
            "fails_turn": True,
        }
        holder.send(turn_frame(2))
        assert (await holder.next(AskFrame, 2)).turn == 2
        assert life.claude.acts == []


@asynchronous
async def test_a_question_the_platform_refuses_ends_the_turn_with_its_text(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_OUT, login=ASKS_FOR_CODE)
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        asked = await holder.next(AskFrame)
        holder.send(AskRaisedFrame(seq=asked.seq, error="the session takes no question"))
        await holder.next(TurnDoneFrame)
        assert holder.events() == [(1, "error", "the session takes no question")]
        assert process_has_ended(last_auth()["pid"])
        assert life.claude.acts == []


@asynchronous
async def test_an_unreadable_login_ends_the_turn(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=[["exit", 3]])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        await holder.next(TurnDoneFrame)
        assert holder.events() == [(1, "error", "the sign-in status read printed no readable status (3)")]
        assert life.claude.acts == []


@asynchronous
async def test_a_stop_while_the_question_is_open_ends_the_sign_in(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_OUT, login=ASKS_FOR_CODE)
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        asked = await holder.next(AskFrame)
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), InterruptFrame(id="stop", turn=1))
        await holder.next(TurnDoneFrame)
        await until(lambda: process_has_ended(last_auth()["pid"]))
        holder.send(CODE)
        await holder.taken("stop", "code")
        assert holder.events() == []
        assert life.claude.acts == []


@asynchronous
async def test_the_turns_timeout_ends_a_sign_in_that_prints_no_address(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_OUT, login=[FOREVER])
    async with a_life(frame=start_of(turn_timeout_seconds=2)) as (_, holder):
        holder.send(on_login("login"), turn_frame(1))
        await holder.next(TurnDoneFrame)
        text = "the turn ran longer than its timeout of 2 seconds; it was stopped"
        assert holder.events() == [(1, "error", text)]
        await until(lambda: process_has_ended(last_auth()["pid"]))


@asynchronous
async def test_the_turns_clock_stands_while_the_question_is_open_and_runs_on_after_it(
    claude_auth: Callable[..., None],
) -> None:
    claude_auth(status=SIGNED_OUT, login=[*ASKS_FOR_CODE, FOREVER])
    async with a_life(frame=start_of(turn_timeout_seconds=3600, exec_timeout_seconds=7200)) as (_, holder):
        holder.send(on_login("login"), turn_frame(1))
        asked = await holder.next(AskFrame)
        let_pass(2 * 3600)
        # A frame's round trip, in which a timer that was due would have ended the turn.
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), on_login("again"))
        await holder.taken("again")
        assert not any(isinstance(frame, TurnDoneFrame) for frame in holder.read)
        holder.send(CODE)
        await until(lambda: last_auth()["read"])
        let_pass(3600)
        await holder.next(TurnDoneFrame)
        text = "the turn ran longer than its timeout of 3600 seconds; it was stopped"
        assert holder.events() == [(1, "error", text)]
        await until(lambda: process_has_ended(last_auth()["pid"]))


@asynchronous
async def test_a_shutdown_while_the_question_is_open_ends_the_sign_in(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_OUT, login=ASKS_FOR_CODE)
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        asked = await holder.next(AskFrame)
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert process_has_ended(last_auth()["pid"])
        assert life.claude.acts == []
        await life.running


@asynchronous
async def test_a_sign_in_that_was_stopped_ends_before_the_next_turns_begins(claude_auth: Callable[..., None]) -> None:
    # The child keeps the ended process's stderr open, so that its end takes a while.
    claude_auth(status=SIGNED_OUT, login=[["leave_child"], *ASKS_FOR_CODE, ["exit", 0]])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        asked = await holder.next(AskFrame)
        stopped = last_auth()["pid"]
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-0"), InterruptFrame(id="stop", turn=1))
        await holder.next(TurnDoneFrame)
        next_turn = turn_frame(2)
        holder.send(next_turn)
        await holder.taken("stop", next_turn.id)
        assert last_auth()["pid"] == stopped
        await answer_with_the_code(holder, 2, ask=2)
        assert process_has_ended(stopped)
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame, 2)
        assert holder.events() == [(2, "message.final", "done")]
        assert len(life.clients) == 1


@asynchronous
async def test_a_shutdown_waits_for_the_end_of_a_sign_in_that_was_stopped(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_OUT, login=[["leave_child"], *ASKS_FOR_CODE])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        asked = await holder.next(AskFrame)
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), InterruptFrame(id="stop", turn=1))
        await holder.next(TurnDoneFrame)
        ending = life.engine._subprocess._ending
        assert ending is not None
        assert not ending.done()
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert ending.done()
        assert process_has_ended(last_auth()["pid"])
        await life.running


@asynchronous
async def test_a_shutdown_ends_a_login_read_between_turns(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=start_of()) as (life, holder):
        await a_signed_in_turn(life, holder)
        read_before = last_auth()["pid"]
        claude_auth(status=[FOREVER])
        holder.send(on_login("again", model="two"))
        await until(lambda: last_auth()["pid"] != read_before)
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert process_has_ended(last_auth()["pid"])
        assert len(life.clients) == 1
        await life.running


@pytest.mark.parametrize(
    ("status", "logged"),
    [(SIGNED_OUT, ""), ([["exit", 3]], "the sign-in status read printed no readable status (3)")],
    ids=["signed out", "unreadable"],
)
def test_without_a_login_a_restart_between_turns_connects_nothing_and_the_next_turn_asks(
    claude_auth: Callable[..., None], caplog: pytest.LogCaptureFixture, status: list[list[Any]], logged: str
) -> None:
    @asynchronous
    async def run() -> None:
        claude_auth(status=SIGNED_IN)
        async with a_life(frame=start_of()) as (life, holder):
            await a_signed_in_turn(life, holder)
            claude_auth(status=status)
            holder.send(on_login("again", model="two"))
            await life.claude.next(Disconnected)
            # A turn waits for the restart before it.
            await until(lambda: not life.engine._subprocess._one_at_a_time.locked())
            assert len(life.clients) == 1
            assert holder.events() == [(1, "message.final", "done")]
            assert logged in caplog.text
            assert bool(caplog.text) is bool(logged)
            claude_auth(status=SIGNED_OUT, login=ASKS_FOR_CODE)
            holder.send(turn_frame(2))
            assert (await holder.next(AskFrame)).turn == 2

    run()


def refused_login() -> dict[str, Any]:
    return frames.assistant(frames.text("Please run /login")) | {"error": "authentication_failed"}


@asynchronous
async def test_a_login_claude_code_is_refused_under_is_asked_for_again_though_it_is_stored(
    claude_auth: Callable[..., None],
) -> None:
    claude_auth(status=SIGNED_IN, login=[*ASKS_FOR_CODE, ["exit", 0]])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        uuid = await life.next_message()
        life.claude.play(frames.state_changed("running"), refused_login(), frames.result(uuid))
        await holder.next(TurnDoneFrame)
        assert Path("login-failed").exists()
        assert life.disconnects() == 0
        life.claude.play(frames.state_changed("idle"))
        await life.claude.next(Disconnected)
        holder.send(turn_frame(2))
        asked = await holder.next(AskFrame)
        assert len(life.clients) == 1
        holder.send(AskRaisedFrame(seq=asked.seq, ask_id="ask-1"), CODE)
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame, 2)
        assert not Path("login-failed").exists()


@asynchronous
async def test_a_login_refused_in_an_ended_engine_life_is_asked_for_again_in_the_next(
    claude_auth: Callable[..., None],
) -> None:
    claude_auth(status=SIGNED_IN, login=[*ASKS_FOR_CODE, ["exit", 0]])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(1))
        life.claude.play(refused_login(), frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame)
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        await life.running
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(2))
        await answer_with_the_code(holder, 2)
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame)
        assert not Path("login-failed").exists()


@asynchronous
async def test_another_credential_claude_code_is_refused_under_is_no_failed_login() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        life.claude.play(refused_login(), frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame)
        assert not Path("login-failed").exists()


# --- The owner terminal ---------------------------------------------------------------------

WITH_TERMINAL = start_of(remote_control="session-1")
TERMINAL_REQUEST = {"subtype": "remote_control", "enabled": True, "name": "session-1"}


@asynchronous
async def test_the_owner_terminal_starts_at_each_connect_before_the_query(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.answer("remote_control", {})
        await a_signed_in_turn(life, holder)
        assert [type(act) for act in life.claude.acts] == [Connected, Requested, Queried]
        assert life.claude.acts[1] == Requested(TERMINAL_REQUEST, DEADLINE_SECONDS)
        holder.send(on_login("again", model="two"))
        await until(lambda: life.claude.requests == [TERMINAL_REQUEST] * 2)
        assert holder.events() == [(1, "message.final", "done")]


@asynchronous
async def test_a_refused_owner_terminal_is_the_turns_error_and_the_turn_runs(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.refuse("remote_control", "Remote Control initialization failed")
        await a_signed_in_turn(life, holder)
        first = next(frame for frame in holder.read if isinstance(frame, EventFrame)).event
        assert first.data == {"code": "remote_control_refused", "message": "Remote Control initialization failed"}
        assert holder.events()[1:] == [(1, "message.final", "done")]


@asynchronous
async def test_a_terminal_refused_between_turns_is_the_next_turns_first_event(
    claude_auth: Callable[..., None],
) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.answer("remote_control", {})
        await a_signed_in_turn(life, holder)
        life.claude.never_answer("remote_control")
        holder.send(on_login("again", model="two"))
        await until(lambda: len(life.claude.requests) == 2)
        holder.send(turn_frame(2))
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame, 2)
        text = (
            "the engine did not answer the owner terminal's start within "
            f"TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS ({DEADLINE_SECONDS})"
        )
        assert holder.events() == [
            (1, "message.final", "done"),
            (2, "error", text),
            (2, "message.final", "done"),
        ]


@asynchronous
async def test_another_sign_in_has_no_owner_terminal_and_the_turn_says_so() -> None:
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        await a_first_turn(life, holder)
        text = (
            "the owner terminal needs the Claude sign-in; this session runs on the deployment's credential: "
            "connect claude_code with the Claude sign-in"
        )
        assert holder.events() == [(1, "error", text), (1, "message.final", "done")]
        assert life.claude.requests == []


@asynchronous
async def test_a_stop_while_the_terminal_starts_leaves_no_claude_code(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.hold("remote_control")
        holder.send(on_login("login"), turn_frame(1))
        await life.claude.next(Requested)
        holder.send(InterruptFrame(id="stop", turn=1))
        await holder.next(TurnDoneFrame)
        await life.claude.next(Disconnected)
        life.claude.answer("remote_control", {})
        await a_signed_in_turn(life, holder, 2)
        assert life.claude.requests == [TERMINAL_REQUEST] * 2


@asynchronous
async def test_a_shutdown_while_the_terminal_starts_leaves_no_claude_code(claude_auth: Callable[..., None]) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.hold("remote_control")
        holder.send(on_login("login"), turn_frame(1))
        await life.claude.next(Requested)
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert [type(act) for act in life.claude.acts] == [Connected, Requested, Disconnected]
        assert holder.events() == []
        await life.running


@asynchronous
async def test_a_claude_code_that_dies_while_the_terminal_starts_is_the_engines_end(
    claude_auth: Callable[..., None],
) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.hold("remote_control")
        holder.send(on_login("login"), turn_frame(1))
        await life.claude.next(Requested)
        life.claude.die(3)
        last = await holder.to_the_end()
        assert isinstance(last, FatalFrame)
        assert last.message.startswith("ProcessError: Command failed with exit code 3")
        assert life.disconnects() == 1


@asynchronous
async def test_a_line_the_sdk_cannot_take_while_the_terminal_starts_fails_the_turn(
    claude_auth: Callable[..., None],
) -> None:
    claude_auth(status=SIGNED_IN)
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.hold("remote_control")
        holder.send(on_login("login"), turn_frame(1))
        await life.claude.next(Requested)
        life.claude.write_unreadable_line()
        await holder.next(TurnDoneFrame)
        assert holder.events() == [(1, "error", UNREADABLE_LINE)]
        assert life.disconnects() == 1
        life.claude.answer("remote_control", {})
        await a_signed_in_turn(life, holder, 2)


# --- Beside the conversation's acts ---------------------------------------------------------

CHECKPOINTS = {"enable_file_checkpointing": True}


@asynchronous
async def test_a_resume_refused_after_the_sign_in_asks_for_no_second_one(claude_auth: Callable[..., None]) -> None:
    session = Session(Path.cwd())
    claude_auth(status=SIGNED_OUT, login=[*ASKS_FOR_CODE, ["exit", 0]])
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.answer("remote_control", {})
        life.claude.refuse_connect("No conversation found")
        holder.send(on_login("login"), turn_frame(3))
        await answer_with_the_code(holder, 3)
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame)
        assert [type(act) for act in life.claude.acts] == [Connected, Connected, Requested, Queried]
        assert [client.options.resume for client in life.clients] == [session.id, None]
        codes = [frame.event.data.get("code") for frame in holder.read if isinstance(frame, EventFrame)]
        assert codes == ["resume_failed", None]
        assert sum(isinstance(frame, AskFrame) for frame in holder.read) == 1


@asynchronous
async def test_a_turn_whose_sign_in_failed_leaves_the_conversation_to_the_next(
    claude_auth: Callable[..., None],
) -> None:
    session = Session(Path.cwd())
    turns = Path("turns").read_text()
    claude_auth(status=SIGNED_OUT, login=[["exit", 1]])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login"), turn_frame(3))
        await holder.next(TurnDoneFrame)
        assert holder.events() == [(3, "error", "the sign-in process ended (1)")]
        assert Path("turns").read_text() == turns
        claude_auth(status=SIGNED_IN)
        holder.send(turn_frame(4))
        await life.next_message()
        assert [client.options.resume for client in life.clients] == [session.id]


@asynchronous
async def test_a_rewind_needs_no_login_and_starts_no_terminal(claude_auth: Callable[..., None]) -> None:
    session = Session(Path.cwd())
    claude_auth(status=SIGNED_OUT, login=[*ASKS_FOR_CODE, ["exit", 0]])
    async with a_life(frame=WITH_TERMINAL) as (life, holder):
        life.claude.answer("remote_control", {})
        life.claude.answer("rewind_files", {})
        holder.send(on_login("login", **CHECKPOINTS), RewindFrame(id="r-1", turn=2))
        assert await holder.next(RewindResultFrame) == RewindResultFrame(id="r-1", files_restored=True)
        assert [request["subtype"] for request in life.claude.requests] == ["rewind_files"]
        assert not Path("bin/record.json").exists()

        holder.send(turn_frame(3))
        await answer_with_the_code(holder, 3)
        await life.next_message()
        options = life.clients[-1].options
        assert (options.resume, options.resume_session_at) == (session.id, None)
        assert life.claude.requests[1:] == [TERMINAL_REQUEST]
        assert holder.events() == []


@asynchronous
async def test_a_failed_login_waits_for_the_rewind_that_runs_and_the_next_turn_asks(
    claude_auth: Callable[..., None],
) -> None:
    session = Session(Path.cwd())
    claude_auth(status=SIGNED_IN, login=[*ASKS_FOR_CODE, ["exit", 0]])
    async with a_life(frame=start_of()) as (life, holder):
        holder.send(on_login("login", **CHECKPOINTS), turn_frame(3))
        uuid = await life.next_message()
        life.claude.play(refused_login(), frames.result(uuid))
        await holder.next(TurnDoneFrame)
        life.claude.hold("rewind_files")
        holder.send(RewindFrame(id="r-1", turn=2))
        await life.claude.next(Requested)
        # Each is a fact a restart is owed at; the rewind holds the subprocess, so the restart waits for its end.
        holder.send(on_login("again", model="two", **CHECKPOINTS))
        await holder.taken("again")
        await until(lambda: len(life.engine._acts) == 2)
        assert Path("login-failed").exists()
        assert len(life.clients) == 2
        assert not any(isinstance(frame, AskFrame) for frame in holder.read)
        life.claude.answer("rewind_files", {})
        assert await holder.next(RewindResultFrame) == RewindResultFrame(id="r-1", files_restored=True)

        holder.send(turn_frame(4))
        await answer_with_the_code(holder, 4)
        await life.next_message()
        options = life.clients[-1].options
        assert (options.resume, options.resume_session_at) == (session.id, None)
        assert options.model == "two"
        assert not Path("login-failed").exists()
