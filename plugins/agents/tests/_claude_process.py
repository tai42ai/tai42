"""A Claude Code that is a process of its own, behind the SDK's own transport.

It answers every control request with success and every message with a short result. The first one started writes,
at the moment the test names, one long line, by default longer than the SDK's buffer.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Final, Literal

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from ._claude_sdk_fake import SETTINGS_TAKEN, ScriptedClaude

#: The SDK's buffer in these tests, unless one says otherwise.
BUFFER_BYTES: Final = 4096

_PROCESS: Final = """#!{python}
import json, os, sys

log = open({log!r}, "a")
is_first = os.path.getsize({log!r}) == 0


def note(text):
    print(text, file=log, flush=True)


def write(frame):
    print(json.dumps({{"session_id": "c0000000-0000-4000-8000-000000000001", **frame}}), flush=True)


note("start " + " ".join(word for word in sys.argv if word.startswith("--resume")))
for line in sys.stdin:
    message = json.loads(line)
    if message["type"] == "control_request":
        filler = "x" * {line_bytes} if is_first and {moment!r} == "connect" else ""
        told = {{**{taken!r}, "filler": filler}}
        answer = {{"subtype": "success", "request_id": message["request_id"], "response": told}}
        write({{"type": "control_response", "response": answer}})
        if is_first and {moment!r} == "connected":
            write({{"type": "system", "subtype": "status", "filler": "x" * {line_bytes}}})
    elif message["type"] == "user":
        note("message")
        uuid = message["uuid"]
        write({{"type": "system", "subtype": "init", "uuid": "i"}})
        if is_first and {moment!r} == "turn":
            block = {{"type": "text", "text": "x" * {line_bytes}}}
            said = {{"role": "assistant", "type": "message", "model": "m", "content": [block]}}
            write({{"type": "assistant", "parent_tool_use_id": None, "message": said}})
        write({{"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1, "duration_api_ms": 1,
               "num_turns": 1, "result": "short", "uuid": "r", "user_message_uuid": uuid}})
note("end")
"""


def claude_process(
    directory: Path,
    *,
    writes_long_line_at: Literal["connect", "connected", "turn"],
    line_bytes: int = 10 * BUFFER_BYTES,
    buffer_bytes: int = BUFFER_BYTES,
) -> tuple[Callable[[ScriptedClaude, ClaudeAgentOptions], ClaudeSDKClient], Path]:
    """What makes each client of such a process, and the file each process notes its start, messages and end in."""
    executable, log = directory / "claude", directory / "claude.log"
    executable.write_text(
        _PROCESS.format(
            python=sys.executable,
            log=str(log),
            line_bytes=line_bytes,
            moment=writes_long_line_at,
            taken=dict(SETTINGS_TAKEN),
        )
    )
    executable.chmod(0o755)

    def make_client(_: ScriptedClaude, options: ClaudeAgentOptions) -> ClaudeSDKClient:
        return ClaudeSDKClient(replace(options, cli_path=str(executable), max_buffer_size=buffer_bytes))

    return make_client, log
