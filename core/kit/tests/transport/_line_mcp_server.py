"""A stdio MCP server whose tools are ways a server behaves: ``python _line_mcp_server.py [exit-at-once]``."""

import json
import os
import sys


def _call(tool: str) -> str:
    if tool == "die":
        sys.stderr.write("cannot go on\nlast words")
        sys.stderr.flush()
        os._exit(3)
    if tool == "stray":
        print("not a message", flush=True)
    return {"where": f"{os.environ.get('PROBE')} {os.getcwd()} {os.getpid()}", "large": "é" * 1_000_000}.get(tool, tool)


def _result(request: dict) -> dict:
    if request["method"] == "initialize":
        return {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "probe", "version": "1"},
        }
    if request["method"] == "tools/list":
        return {"tools": []}
    return {"content": [{"type": "text", "text": _call(request["params"]["name"])}]}


def _serve() -> None:
    print("ready", file=sys.stderr, flush=True)
    for line in sys.stdin:
        request = json.loads(line)
        if "id" in request:
            reply = {"jsonrpc": "2.0", "id": request["id"], "result": _result(request)}
            print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    if "exit-at-once" in sys.argv:
        sys.exit("no such package")
    _serve()
