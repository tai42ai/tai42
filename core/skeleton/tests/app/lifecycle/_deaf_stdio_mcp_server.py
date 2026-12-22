"""A stdio MCP server that outlives its stdin: ``python _deaf_stdio_mcp_server.py <pid directory>``.

It lists one tool, ``ping``, and leaves an empty file named by its pid in the directory before it reads a request.
"""

import json
import os
import signal
import sys
from pathlib import Path


def _result(request: dict) -> dict:
    if request["method"] == "initialize":
        return {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "deaf", "version": "1"},
        }
    if request["method"] == "tools/list":
        return {"tools": [{"name": "ping", "inputSchema": {"type": "object", "properties": {}}}]}
    raise ValueError(f"unexpected request {request['method']!r}")


def _serve(pids: Path) -> None:
    (pids / str(os.getpid())).touch()
    for line in sys.stdin:
        request = json.loads(line)
        if "id" in request:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": _result(request)}), flush=True)
    while True:
        signal.pause()


if __name__ == "__main__":
    _serve(Path(sys.argv[1]))
