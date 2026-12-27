"""A stand-in for the ``claude`` binary: a process that plays the steps a test scripts.

``write_claude`` writes the executable a test passes as the binary, which plays the same steps whatever it is
asked, and ``write_claude_commands`` one with steps of its own for each ``auth`` command and for a session, which
any other command line starts. Each step is a list, its name first:

- ``["out", text]`` and ``["err", text]`` write to a stream and flush it;
- ``["read"]`` reads a line of stdin and records it;
- ``["close_stdin"]`` closes stdin;
- ``["serve_until", subtype]`` grants each control request, until it has read one of that subtype, and records that;
- ``["leave_child"]`` starts a child that outlives the process for a while and keeps its streams open;
- ``["sleep", seconds]`` waits;
- ``["exit", code]`` ends the process.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

#: Longer than any deadline a test sets.
FOREVER = ["sleep", 120]

#: What ``auth status`` does with a login that stands, and with none.
SIGNED_IN = [["out", '{"loggedIn": true, "loginExpiresAt": null}']]
SIGNED_OUT = [["out", '{"loggedIn": false, "loginExpiresAt": null}'], ["exit", 1]]

#: The step in which ``auth login`` prints the address its person opens.
ADDRESS = "https://claude.ai/oauth/authorize?code=true&state=abc"
PRINTS_ADDRESS = ["out", f"If the browser didn't open, visit:\n{ADDRESS}\n"]


def write_claude(directory: Path, *steps: list[Any]) -> str:
    """Write the executable that plays ``steps``, and return its path."""
    return write_claude_commands(directory, status=steps, login=steps)


def write_claude_commands(
    directory: Path, *, status: Sequence[list[Any]], login: Sequence[list[Any]], session: Sequence[list[Any]] = ()
) -> str:
    """Write the executable that plays the steps of ``auth status``, of ``auth login`` or else of a session."""
    (directory / "steps.json").write_text(json.dumps({"status": status, "login": login, "session": session}))
    binary = directory / "claude"
    command = shlex.join([sys.executable, "-I", "-S", str(Path(__file__).resolve()), str(directory)])
    binary.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    binary.chmod(0o755)
    return str(binary)


def read_record(directory: Path) -> dict[str, Any]:
    """What the last process recorded: its pid, arguments, directory, variables' names, and the lines it read."""
    return json.loads((directory / "record.json").read_text())


def _play(directory: Path, arguments: list[str]) -> None:
    record: dict[str, Any] = {
        "pid": os.getpid(),
        "arguments": arguments,
        "cwd": str(Path.cwd()),
        "variables": sorted(os.environ),
        "read": [],
    }

    def save() -> None:
        # Whole at every moment, for a test that reads it as this runs.
        (directory / "record").write_text(json.dumps(record))
        (directory / "record").replace(directory / "record.json")

    save()
    command = arguments[1] if arguments[0] == "auth" else "session"
    for name, *values in json.loads((directory / "steps.json").read_text())[command]:
        match name:
            case "out" | "err":
                stream = sys.stdout if name == "out" else sys.stderr
                stream.buffer.write(values[0].encode())
                stream.flush()
            case "read":
                record["read"].append(sys.stdin.readline())
                save()
            case "serve_until":
                # The answer to the question which settings it runs on, too.
                granted = {"sources": [{"source": "flagSettings", "settings": {}}]}
                while (message := json.loads(sys.stdin.readline()))["request"]["subtype"] != values[0]:
                    response = {"subtype": "success", "request_id": message["request_id"], "response": granted}
                    print(json.dumps({"type": "control_response", "response": response}), flush=True)
                record["read"].append(message["request"])
                save()
            case "close_stdin":
                os.close(0)
            case "leave_child":
                subprocess.Popen(["sleep", "5"])
            case "sleep":
                time.sleep(values[0])
            case "exit":
                os._exit(values[0])
            case _:
                raise ValueError(f"no step {name}")


if __name__ == "__main__":
    _play(Path(sys.argv[1]), sys.argv[2:])
