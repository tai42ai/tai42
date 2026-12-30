"""A stdio MCP server whose tool ``relay`` sends requests of its own while it is called: ``python _calling_server.py``.

Each of its ``requests`` is sent in turn, a ``tai42/tools/call`` of ``name`` with ``arguments`` unless it names a
``method`` and its ``params``, and its answer awaited unless ``wait`` is false. The call then answers with the
answers it got, or with an error where ``fail`` is true.
"""

import itertools
import json
import sys
import threading

from tai42_kit.time_testing import park_until_blocking

_ids = itertools.count(1)
_writing = threading.Lock()
_answers = {}


def _send(message: dict) -> None:
    with _writing:
        print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def _asked(request: dict, call: str) -> dict | None:
    """The answer to ``request``, sent under the call ``call``; ``None`` where it is not awaited."""
    method = request.get("method", "tai42/tools/call")
    params = request.get("params")
    if params is None:
        called = {"name": request["name"], "arguments": request.get("arguments", {})}
        params = {**called, "call": request.get("call", call)}
    asked = f"asked-{next(_ids)}"
    answered = _answers[asked] = threading.Event(), {}
    _send({"id": asked, "method": method, "params": params})
    if not request.get("wait", True):
        return None
    park_until_blocking(answered[0])
    return {part: answered[1][part] for part in ("result", "error") if part in answered[1]}


def _call(message: dict) -> None:
    params = message["params"]
    arguments = params.get("arguments") or {}
    call = (params.get("_meta") or {}).get("tai42/call", "no-call")
    answers = [_asked(request, call) for request in arguments.get("requests", [])]
    if arguments.get("fail"):
        _send({"id": message["id"], "error": {"code": -32603, "message": "the tool failed"}})
        return
    told = {"call": call, "answers": answers}
    result = {"content": [{"type": "text", "text": json.dumps(told)}], "structuredContent": told}
    _send({"id": message["id"], "result": result})


if __name__ == "__main__":
    for line in sys.stdin:
        message = json.loads(line)
        if "method" not in message:
            answered, answer = _answers[message["id"]]
            answer.update(message)
            answered.set()
        elif message["method"] == "initialize":
            info = {"name": "calling", "version": "1"}
            version = message["params"]["protocolVersion"]
            result = {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": info}
            _send({"id": message["id"], "result": result})
        elif message["method"] == "tools/list":
            _send({"id": message["id"], "result": {"tools": [{"name": "relay", "inputSchema": {"type": "object"}}]}})
        elif message["method"] == "tools/call":
            threading.Thread(target=_call, args=(message,), daemon=True).start()
