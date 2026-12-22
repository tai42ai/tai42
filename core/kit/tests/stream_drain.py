"""Read an async stream to its end."""

from __future__ import annotations

from collections.abc import AsyncIterable


async def drain[T](stream: AsyncIterable[T]) -> list[T]:
    """Every item ``stream`` yields, in order."""
    return [item async for item in stream]
