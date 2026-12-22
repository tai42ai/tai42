"""The attach's stored cursor: where it lives, and that it is read back, replaced and discarded."""

from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tai42_cli.commands._session_cursor import SessionCursor


@pytest.fixture(autouse=True)
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    ("server_url", "server"),
    [
        ("http://tai.example:8000", "tai.example:8000"),
        ("https://tai.example", "tai.example"),
        ("https://tai.example/base/", "tai.example"),
        ("https://alice:secret@tai.example:8443", "tai.example:8443"),
    ],
)
def test_path_is_per_server_and_session(config_home: Path, server_url: str, server: str) -> None:
    assert SessionCursor(server_url, "s1").path == config_home / "tai" / "sessions" / server / "s1"


def test_path_falls_back_to_the_home_config_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))

    path = SessionCursor("http://tai.example", "s1").path

    assert path == tmp_path / ".config" / "tai" / "sessions" / "tai.example" / "s1"


def test_session_id_is_one_path_segment(config_home: Path) -> None:
    path = SessionCursor("http://tai.example", "../a/b").path

    assert path.parent == config_home / "tai" / "sessions" / "tai.example"


def test_absent_cursor_reads_none() -> None:
    assert SessionCursor("http://tai.example", "s1").read() is None


def test_written_cursor_is_read_by_a_later_run() -> None:
    SessionCursor("http://tai.example", "s1").write("7")

    assert SessionCursor("http://tai.example", "s1").read() == "7"


def test_write_replaces_the_stored_id() -> None:
    cursor = SessionCursor("http://tai.example", "s1")
    cursor.write("10")
    cursor.write("9")

    assert cursor.read() == "9"
    assert list(cursor.path.parent.iterdir()) == [cursor.path]


def test_a_process_ended_inside_a_write_leaves_the_stored_id() -> None:
    cursor = SessionCursor("http://tai.example", "s1")
    cursor.write("7")
    # A file size limit of zero ends the process at the first byte it writes to a file.
    ended_inside_a_write = """
import resource, signal
from tai42_cli.commands._session_cursor import SessionCursor
cursor = SessionCursor("http://tai.example", "s1")
signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
cursor.write("8")
"""

    ended = subprocess.run([sys.executable, "-c", ended_inside_a_write], capture_output=True, text=True)

    assert ended.returncode == -signal.SIGXFSZ, ended.stderr
    assert cursor.read() == "7"


def test_cursors_of_other_sessions_and_servers_are_separate() -> None:
    SessionCursor("http://tai.example", "s1").write("7")

    assert SessionCursor("http://tai.example", "s2").read() is None
    assert SessionCursor("http://tai.example:8000", "s1").read() is None


def test_discard_removes_the_stored_id() -> None:
    cursor = SessionCursor("http://tai.example", "s1")
    cursor.write("7")

    cursor.discard()

    assert cursor.read() is None
    assert not cursor.path.exists()


def test_discard_without_a_stored_id_does_nothing() -> None:
    cursor = SessionCursor("http://tai.example", "s1")

    cursor.discard()

    assert cursor.read() is None


def test_an_unreadable_or_unwritable_place_raises(config_home: Path) -> None:
    (config_home / "tai").write_text("a file where the directory belongs")
    cursor = SessionCursor("http://tai.example", "s1")

    with pytest.raises(NotADirectoryError):
        cursor.read()
    with pytest.raises(NotADirectoryError):
        cursor.write("7")
