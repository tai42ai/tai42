"""A stdio MCP server that answers a call with what it runs as: ``python _line_server.py [exit-at-once]``.

``hold-until <path>`` has it answer its handshake once the file ``path`` is there.
"""

import json
import os
import sys

from tai42_kit.time_testing import poll_until_blocking


def _result(request: dict) -> dict:
    if request["method"] == "initialize":
        if "hold-until" in sys.argv:
            poll_until_blocking(lambda: os.path.exists(sys.argv[-1]))
        return {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "probe", "version": "1"},
        }
    if request["method"] == "tools/list":
        return {"tools": [{"name": "where", "inputSchema": {"type": "object"}}]}
    ran_as = {
        "pid": os.getpid(),
        "env": {name: os.environ.get(name) for name in ("HOME", "LAUNCHED", "GIVEN")},
        "meta": request["params"].get("_meta"),
        "arguments": request["params"].get("arguments"),
    }
    return {"content": [{"type": "text", "text": json.dumps(ran_as)}]}


if __name__ == "__main__":
    if "exit-at-once" in sys.argv:
        sys.exit("no such package")
    for line in sys.stdin:
        message = json.loads(line)
        if "id" in message:
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": _result(message)}), flush=True)
