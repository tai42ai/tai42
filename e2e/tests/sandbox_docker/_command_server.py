"""An MCP server over stdio that says where it runs and what it can reach: a program of the standard library alone,
so the image or the host it runs on needs a ``python3`` and nothing else.

It answers a fingerprint of each ``E2E_`` variable of its environment, never the value, and exits at once where
``E2E_ACCESS_KEY`` is ``REFUSED_KEY``.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

REFUSED_KEY = "refused-key"

_DIAL_SECONDS = 3


def _where() -> dict[str, Any]:
    return {
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "home": os.environ["HOME"],
        "cwd": str(Path.cwd()),
        "env": {
            name: hashlib.sha256(value.encode()).hexdigest()[:12]
            for name, value in os.environ.items()
            if name.startswith("E2E_")
        },
    }


def _write(path: str, text: str) -> dict[str, Any]:
    Path(path).expanduser().write_text(text, encoding="utf-8")
    return {}


def _read(path: str) -> dict[str, Any]:
    file = Path(path).expanduser()
    return {"text": file.read_text(encoding="utf-8") if file.exists() else None}


def _dial(host: str, port: int) -> dict[str, Any]:
    try:
        socket.create_connection((host, port), timeout=_DIAL_SECONDS).close()
    except OSError:
        return {"opened": False}
    return {"opened": True}


_TEXT = {"type": "string"}
_TOOLS = {
    "where": (_where, "Where this server runs and the fingerprints of what its environment gives it.", {}),
    "write": (_write, "Write a text file.", {"path": _TEXT, "text": _TEXT}),
    "read": (_read, "Read a text file; null where there is none.", {"path": _TEXT}),
    "dial": (_dial, "Whether a connection to a host opens.", {"host": _TEXT, "port": {"type": "integer"}}),
}


def _answer(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """The result of the request ``method``, or ``None`` for a method this server has not."""
    if method == "initialize":
        return {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "command-server", "version": "0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {
            "tools": [
                {
                    "name": name,
                    "description": description,
                    "inputSchema": {"type": "object", "properties": properties, "required": list(properties)},
                }
                for name, (_, description, properties) in _TOOLS.items()
            ]
        }
    if method == "tools/call":
        said = _TOOLS[params["name"]][0](**(params.get("arguments") or {}))
        return {"content": [{"type": "text", "text": json.dumps(said)}], "structuredContent": said}
    return None


def main() -> None:
    """Answer each request line of stdin on stdout, until stdin ends."""
    if os.environ.get("E2E_ACCESS_KEY") == REFUSED_KEY:
        sys.exit("the access key was refused")
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message or "method" not in message:
            continue
        result = _answer(message["method"], message.get("params") or {})
        outcome = {"error": {"code": -32601, "message": "Method not found"}} if result is None else {"result": result}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], **outcome}), flush=True)


if __name__ == "__main__":
    main()
