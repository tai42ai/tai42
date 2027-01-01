"""The ``tai`` app in a process whose output goes into a pipe the reader leaves early."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_TAI_WITH_SCOPES = """
import sys
import pytest
sys.path.insert(0, sys.argv[1])
from remote_harness import data_response, serve_through
from tai42_cli.app import app
answer = {"user_id": "alice", "scopes": ["read"] * int(sys.argv[2])}
with pytest.MonkeyPatch.context() as monkeypatch:
    serve_through(monkeypatch, lambda _: data_response(answer))
    app([*sys.argv[3:], "auth", "whoami"], prog_name="tai")
"""


def _whoami(options: list[str], *, scopes: int, stdout: int) -> subprocess.Popen[bytes]:
    """``tai <options> auth whoami`` as a process, answered with ``scopes`` scopes."""
    arguments = [str(Path(__file__).parent), str(scopes), *options]
    return subprocess.Popen([sys.executable, "-c", _TAI_WITH_SCOPES, *arguments], stdout=stdout, stderr=subprocess.PIPE)


@pytest.mark.parametrize(
    ("options", "first_lines"),
    [(["--json"], [b"{\n", b'  "user_id": "alice",\n']), ([], [b"field    value\n", b"-------  -----\n"])],
    ids=["json", "table"],
)
def test_a_reader_gone_after_the_first_lines_ends_the_command_quietly(
    options: list[str], first_lines: list[bytes]
) -> None:
    # Several times what a pipe buffers: the process is still writing when its reader leaves.
    with _whoami(options, scopes=200_000, stdout=subprocess.PIPE) as tai:
        assert tai.stdout is not None
        assert tai.stderr is not None
        assert [tai.stdout.readline() for _ in first_lines] == first_lines
        tai.stdout.close()
        printed_on_stderr = tai.stderr.read()

    assert (tai.returncode, printed_on_stderr) == (1, b"")


@pytest.mark.parametrize("options", [["--json"], []], ids=["json", "table"])
def test_a_reader_gone_before_the_last_bytes_ends_the_command_quietly(options: list[str]) -> None:
    # The whole answer fits the process's own buffer, so only a flush meets the closed pipe.
    reader, writer = os.pipe()
    os.close(reader)
    with _whoami(options, scopes=1, stdout=writer) as tai:
        os.close(writer)
        assert tai.stderr is not None
        printed_on_stderr = tai.stderr.read()

    assert (tai.returncode, printed_on_stderr) == (1, b"")
