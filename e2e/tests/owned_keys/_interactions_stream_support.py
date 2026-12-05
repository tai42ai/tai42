"""The interactions stream door's URL on a replica, addressed through the stack's ``origin()``."""

from __future__ import annotations

from tai42_e2e.stack import TaiStack


def interactions_stream_url(stack: TaiStack, port: int) -> str:
    return f"{stack.origin(port)}/api/interactions/stream"
