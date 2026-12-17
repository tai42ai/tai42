"""The engine's daemon killed: what it started for the Claude sign-in and the owner's terminal ends with it."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tai42_kit.process_testing import process_has_ended

from tai42_agents.claude_code.engine.codec import write_down_frame
from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE
from tai42_agents.claude_code.engine.protocol import AskFrame

from ._asynchronous import asynchronous
from ._claude_login_process import FOREVER, PRINTS_ADDRESS, SIGNED_IN, SIGNED_OUT, read_record, write_claude_commands
from ._claude_turn_engine import turn_frame
from ._engine_home import EngineHome, kill, start_daemon, start_of
from ._engine_life import ATTACH, Holder, on_login
from ._session_home import enter_session_home
from ._waits import until, wait_until

#: The engine's own commands, the Claude Code they run a test's.
_ENTRY = """
import sys
from pathlib import Path
from engine import composition, tai_engine

composition.bundled_claude_path = lambda: str(Path("claude").resolve())
raise SystemExit(tai_engine.main(sys.argv[1:]))
"""


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[EngineHome]:
    enter_session_home(tmp_path, monkeypatch)
    monkeypatch.setenv(WORKSPACE_VARIABLE, str(tmp_path))
    home = EngineHome(Path.cwd(), entry="engine_of_a_test")
    (home.path / "engine_of_a_test.py").write_text(_ENTRY)
    yield home
    home.end()


def start(home: EngineHome, **members: Any) -> int:
    """Start a daemon on ``home``, and return its process id."""
    start_daemon(home, write_down_frame(start_of(**members)))
    (daemon,) = home.pids()
    return daemon


def assert_ends_with(daemon: int, home: EngineHome) -> None:
    """Assert that the newest process of Claude Code's ends once ``daemon`` is killed, before the home is free."""
    process = read_record(home.path)["pid"]
    assert not process_has_ended(process)
    assert os.getpgid(process) == daemon

    kill(daemon)

    wait_until(home.lock_is_free)
    assert process_has_ended(process)


def test_a_sign_in_that_waits_for_its_code_ends_with_a_killed_daemon(home: EngineHome) -> None:
    write_claude_commands(home.path, status=SIGNED_OUT, login=[PRINTS_ADDRESS, FOREVER])
    daemon = start(home)

    @asynchronous
    async def run() -> None:
        holder = await Holder.join(ATTACH, on_login("login"), turn_frame(1))
        await holder.next(AskFrame)
        holder.close()

    run()
    assert read_record(home.path)["arguments"] == ["auth", "login", "--claudeai"]
    assert_ends_with(daemon, home)


def test_the_claude_code_an_owner_terminal_runs_on_ends_with_a_killed_daemon(home: EngineHome) -> None:
    write_claude_commands(home.path, status=SIGNED_IN, login=[], session=[["serve_until", "remote_control"], FOREVER])
    daemon = start(home, remote_control="session-1")

    @asynchronous
    async def run() -> None:
        holder = await Holder.join(ATTACH, on_login("login"), turn_frame(1))
        await until(lambda: (home.path / "record.json").exists() and read_record(home.path)["read"])
        holder.close()

    run()
    # The terminal is a request to the Claude Code that runs, and no process beside it.
    assert read_record(home.path)["read"] == [{"subtype": "remote_control", "enabled": True, "name": "session-1"}]
    assert_ends_with(daemon, home)
