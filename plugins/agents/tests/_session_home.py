"""A test's session home: this process's home, Claude Code's store on it, and the engine's home in it."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_agents.claude_code.declaration import ENGINE_HOME


def enter_session_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make ``home`` this process's home as a session's is, and return the engine's home made in it.

    Claude Code's store is the one under ``home``, and the working directory is the engine's home, as the
    engine's own is.
    """
    engine_home = home / Path(ENGINE_HOME).name
    engine_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.chdir(engine_home)
    return engine_home
