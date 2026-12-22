"""Python and the ``tai`` app in a child interpreter whose locale encoding is ASCII.

The locale encoding is fixed at interpreter start, so only a child shows what a read
that leaves its encoding to the locale does.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def run_python_under_ascii_locale(code: str, *args: str, stdin: bytes | None = None) -> tuple[int, str]:
    """Run ``code`` with ``args`` and ``stdin`` in an ASCII-locale child; return its exit code and output."""
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONIOENCODING", "LANG", "LC_CTYPE"}}
    env.update(LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", COLUMNS="200", NO_COLOR="1", TERM="dumb")
    child = subprocess.run(
        [sys.executable, "-c", code, *args],
        input=stdin,
        capture_output=True,
        env=env,
        timeout=120,
        check=False,
    )
    return child.returncode, (child.stdout + child.stderr).decode("utf-8", errors="replace")


_TAI_AGAINST_A_RECORDING_SERVER = """
import json, sys
import pytest
sys.path.insert(0, sys.argv[1])
from remote_harness import data_response, serve_through
from tai42_cli.app import app
def handler(request):
    with open(sys.argv[2], "ab") as bodies:
        bodies.write(request.content + b"\\n")
    return data_response({})
with pytest.MonkeyPatch.context() as monkeypatch:
    serve_through(monkeypatch, handler)
    app(json.loads(sys.argv[3]), prog_name="tai")
"""


def run_cli_under_ascii_locale(args: list[str], *, stdin: bytes | None = None) -> tuple[int, str, list[Any]]:
    """The ``tai`` app on the child's own stdio, every request answered ``{"data": {}}``.

    Returns the exit code, the output and each request's JSON body.
    """
    with tempfile.TemporaryDirectory() as scratch:
        bodies_path = Path(scratch) / "bodies.jsonl"
        bodies_path.touch()
        exit_code, output = run_python_under_ascii_locale(
            _TAI_AGAINST_A_RECORDING_SERVER, str(Path(__file__).parent), str(bodies_path), json.dumps(args), stdin=stdin
        )
        bodies = [json.loads(line) for line in bodies_path.read_bytes().splitlines()]
    return exit_code, output, bodies
