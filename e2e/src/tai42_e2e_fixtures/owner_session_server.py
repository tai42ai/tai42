"""An MCP server over stdio that says what a call carried from its owner: a program of the standard library alone,
so the image or the host it runs on needs a ``python3`` and nothing else.

Its one tool answers a fingerprint of each value given it, never the value.
"""

from __future__ import annotations

import hashlib
import json
import sys
from typing import Any

TOOL = "given"
_TOOLS = [
    {
        "name": TOOL,
        "description": "What this call was given of its owner's: fingerprints alone.",
        "inputSchema": {"type": "object", "properties": {}},
    }
]


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _given(meta: dict[str, Any]) -> dict[str, Any]:
    connections = {
        connector_id: {
            key: _fingerprint(value)
            for key, value in (credential.get("fields") or {"access_token": credential["access_token"]}).items()
        }
        for connector_id, credential in meta.get("tai42/connections", {}).items()
    }
    variables = {name: _fingerprint(value) for name, value in meta.get("tai42/variables", {}).items()}
    return {"connections": connections, "variables": variables}


def answer(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """The result of the request ``method``, or ``None`` for a method this server has not."""
    if method == "initialize":
        return {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "owner-session", "version": "0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": _TOOLS}
    if method == "tools/call" and params["name"] == TOOL:
        given = _given(params.get("_meta") or {})
        return {"content": [{"type": "text", "text": json.dumps(given)}], "structuredContent": given}
    return None


def main() -> None:
    """Answer each request line of stdin on stdout, until stdin ends."""
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message or "method" not in message:
            continue
        result = answer(message["method"], message.get("params") or {})
        outcome = {"error": {"code": -32601, "message": "Method not found"}} if result is None else {"result": result}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], **outcome}), flush=True)


if __name__ == "__main__":
    main()
