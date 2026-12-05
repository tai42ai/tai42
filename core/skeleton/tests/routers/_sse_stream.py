"""The chunks a streaming route response yields, and the JSON payloads of its server-sent events."""

from __future__ import annotations

import json

from starlette.responses import Response, StreamingResponse


async def stream_chunks(response: Response) -> list[str]:
    """Every chunk a streaming response yields, decoded to text."""
    assert isinstance(response, StreamingResponse)
    out: list[str] = []
    async for chunk in response.body_iterator:
        out.append(chunk if isinstance(chunk, str) else bytes(chunk).decode())
    return out


def sse_data_payloads(frames: list[str]) -> list[dict]:
    """The JSON payload of each ``data:`` frame, keep-alive comments dropped."""
    out: list[dict] = []
    for frame in frames:
        if frame.startswith(":"):
            continue
        assert frame.startswith("data: "), frame
        out.append(json.loads(frame[len("data: ") :].strip()))
    return out
