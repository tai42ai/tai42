"""The event a session stream writes for a call's reply."""

from __future__ import annotations

import json


def reply_event(request_id: int) -> bytes:
    """The ``message`` event a session stream writes for the reply to ``request_id``."""
    reply = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": {}})
    return f"event: message\r\ndata: {reply}\r\n\r\n".encode()
