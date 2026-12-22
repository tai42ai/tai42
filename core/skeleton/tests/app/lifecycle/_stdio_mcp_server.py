"""A stdio MCP server that outlives its stdin: ``python _stdio_mcp_server.py <directory> [ignore-term]``.

It lists one tool, ``ping``. Before it reads a request it leaves an empty file named by its pid in ``pids`` of the
directory; each call of ``ping`` adds a line to ``calls`` there and is answered once ``answer`` exists there.
"""

import json
import os
import signal
import sys
from pathlib import Path

from tai42_kit.time_testing import poll_until_blocking


def _result(request: dict, directory: Path) -> dict:
    if request["method"] == "initialize":
        return {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "deaf", "version": "1"},
        }
    if request["method"] == "tools/list":
        return {"tools": [{"name": "ping", "inputSchema": {"type": "object", "properties": {}}}]}
    if request["method"] == "tools/call":
        with (directory / "calls").open("a") as calls:
            calls.write("ping\n")
        poll_until_blocking((directory / "answer").exists)
        return {"content": [{"type": "text", "text": "pong"}]}
    raise ValueError(f"unexpected request {request['method']!r}")


def _serve(directory: Path, *options: str) -> None:
    if "ignore-term" in options:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (directory / "pids" / str(os.getpid())).touch()
    for line in sys.stdin:
        request = json.loads(line)
        if "id" in request:
            print(
                json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": _result(request, directory)}), flush=True
            )
    while True:
        signal.pause()


if __name__ == "__main__":
    _serve(Path(sys.argv[1]), *sys.argv[2:])
