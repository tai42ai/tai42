"""A stdio MCP server that outlives its stdin: ``python _stdio_mcp_server.py <pid file> <initialize> [ignore-term]``.

``<initialize>`` is what it does with the request: ``answer`` it, ``refuse`` it, or stay ``silent``. The pid file
appears whole, once the server's signal handling is set.
"""

import json
import os
import signal
import sys
from pathlib import Path


def _reply(request: dict, initialize: str) -> dict | None:
    if initialize == "refuse":
        return {"error": {"code": -32000, "message": "the server refuses this client"}}
    if initialize == "silent":
        return None
    return {
        "result": {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {},
            "serverInfo": {"name": "probe", "version": "1"},
        }
    }


def _serve(pid_file: Path, initialize: str, *options: str) -> None:
    if "ignore-term" in options:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    written = pid_file.with_suffix(".part")
    written.write_text(str(os.getpid()))
    written.rename(pid_file)
    for line in sys.stdin:
        request = json.loads(line)
        if request.get("method") == "initialize" and (reply := _reply(request, initialize)) is not None:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}), flush=True)
    while True:
        signal.pause()


if __name__ == "__main__":
    _serve(Path(sys.argv[1]), *sys.argv[2:])
