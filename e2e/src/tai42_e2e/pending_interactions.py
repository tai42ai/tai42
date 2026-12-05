"""The pending interactions a replica's paged pending-list door lists, as a caller reads them over HTTP: one page of
them, an interaction whose payload carries a question waited for, and whether one is listed now."""

from __future__ import annotations

import json

import httpx

from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async


async def listed_pending(stack: TaiStack, port: int, *, timeout: float = 3.0) -> list[dict]:
    """One read of the paged pending-list door on ``port``: every pending item."""
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(f"{stack.origin(port)}/api/interactions", params={"page": 1, "pageSize": 200})
        resp.raise_for_status()
        return list(resp.json()["data"]["items"])


async def pending_item(stack: TaiStack, port: int, question: str, *, deadline: float = 8.0) -> dict:
    """Poll the pending-list door on ``port`` until an item whose payload carries ``question`` appears; return the
    whole item. A failed page read is retried until the deadline."""

    async def probe() -> dict | None:
        try:
            items = await listed_pending(stack, port, timeout=2.0)
        except httpx.HTTPError:
            return None
        return next((item for item in items if question in json.dumps(item)), None)

    return await wait_for_async(
        probe, deadline=deadline, message=f"pending interaction for {question!r} never appeared on port {port}"
    )


async def is_pending(stack: TaiStack, port: int, question: str) -> bool:
    """Whether a pending interaction carrying ``question`` is listed on ``port`` right now (one read, no wait)."""
    return any(question in json.dumps(item) for item in await listed_pending(stack, port))


__all__ = ["is_pending", "listed_pending", "pending_item"]
