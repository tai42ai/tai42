"""The engine runs Claude Code in the session's workspace, the root its command is given, wherever that root is."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.codec import write_down_frame
from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE

from ._asynchronous import asynchronous
from ._claude_login_process import FOREVER, SIGNED_IN, read_record, write_claude_commands
from ._claude_turn_engine import turn_frame
from ._engine_home import EngineHome, start_daemon, start_of
from ._engine_life import ATTACH, Holder, on_login
from ._session_home import enter_session_home
from ._waits import until

#: The engine's own entry, the Claude Code it runs a test's.
_ENTRY = """
import sys
from pathlib import Path
from engine import composition, tai_engine

composition.bundled_claude_path = lambda: str(Path("claude").resolve())
raise SystemExit(tai_engine.main(sys.argv[1:]))
"""


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host folder as the session's workspace, named to every command the test runs."""
    folder = tmp_path / "a-session-workspace"
    folder.mkdir()
    monkeypatch.setenv(WORKSPACE_VARIABLE, str(folder))
    return folder


@pytest.fixture
def home(tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[EngineHome]:
    enter_session_home(tmp_path / "home", monkeypatch)
    home = EngineHome(Path.cwd(), entry="engine_of_a_test")
    (home.path / "engine_of_a_test.py").write_text(_ENTRY)
    yield home
    home.end()


def test_a_turn_runs_claude_code_in_the_workspace_the_start_names(home: EngineHome, workspace: Path) -> None:
    write_claude_commands(home.path, status=SIGNED_IN, login=[], session=[["serve_until", "initialize"], FOREVER])
    start_daemon(home, write_down_frame(start_of()))

    @asynchronous
    async def run() -> None:
        holder = await Holder.join(ATTACH, on_login("login"), turn_frame(1))
        await until(lambda: (home.path / "record.json").exists() and read_record(home.path)["read"])
        holder.close()

    run()
    assert read_record(home.path)["cwd"] == str(workspace)
    assert "Working directory does not exist" not in home.log()
