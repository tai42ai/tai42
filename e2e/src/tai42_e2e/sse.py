"""A live server-sent-events stream read as the frames it carries."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx


async def sse_frames(response: httpx.Response) -> AsyncIterator[str]:
    """Yield complete SSE frames (``\\n\\n``-terminated) off a live stream."""
    buffer = ""
    async for chunk in response.aiter_text():
        buffer += chunk
        while "\n\n" in buffer:
            frame, buffer = buffer.split("\n\n", 1)
            yield frame


__all__ = ["sse_frames"]
