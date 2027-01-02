"""The body a streaming route response sends, as its generator or its decoded chunks."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from starlette.responses import Response, StreamingResponse


async def stream_chunks(response: Response) -> list[str]:
    """Every chunk a streaming response yields, decoded to text."""
    assert isinstance(response, StreamingResponse)
    out: list[str] = []
    async for chunk in response.body_iterator:
        out.append(chunk if isinstance(chunk, str) else bytes(chunk).decode())
    return out


def stream_of(response: Response) -> AsyncGenerator[Any]:
    """The frames the streaming ``response`` sends."""
    assert isinstance(response, StreamingResponse)
    assert isinstance(response.body_iterator, AsyncGenerator)
    return response.body_iterator
