"""A session's home with a conversation on it, as an engine finds it."""

from __future__ import annotations

from pathlib import Path

import pytest

from ._claude_transcript_fake import ScriptedTranscript

#: A secret value that was placed.
SECRET = "s3cr3t-value"


def enter_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make ``home`` the session's home, the working directory its engine's home as in a session."""
    engine_home = home / ".tai42"
    engine_home.mkdir()
    monkeypatch.chdir(engine_home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return home


class Session:
    """A conversation of two turns on the home: in the transcript, on the ledger, and its id stored."""

    def __init__(self, workspace: Path) -> None:
        self.script = ScriptedTranscript(workspace)
        self.id = self.script.conversation_id
        self.first = self.script.user("one")
        self.first_end = self.script.assistant("reply")
        self.second = self.script.user("two")
        self.second_end = self.script.assistant("reply")
        write("sdk-session-id", self.id)
        write("turns", f"1 {self.first}", f"2 {self.second}")


def write(name: str, *lines: str) -> None:
    Path(name).write_text("".join(f"{line}\n" for line in lines))


def lines(name: str) -> list[str]:
    return Path(name).read_text().splitlines()


def owe_what_cannot_be_redacted(home: Path) -> str:
    """Leave the redaction of a placed value owed, whose rewrite fails, and return the failure's text."""
    write("placed-values", f'"{SECRET}"')
    store = home / ".claude"
    store.write_text("no directory")
    return f"NotADirectoryError: [Errno 20] Not a directory: '{store}' at {store}"
