"""The chunks a streaming route response yields."""

from __future__ import annotations

from starlette.responses import Response, StreamingResponse


async def stream_chunks(response: Response) -> list[str]:
    """Every chunk a streaming response yields, decoded to text."""
    assert isinstance(response, StreamingResponse)
    out: list[str] = []
    async for chunk in response.body_iterator:
        out.append(chunk if isinstance(chunk, str) else bytes(chunk).decode())
    return out
