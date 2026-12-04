"""Reading and raising asks as a given caller: the paged pending list and the ``ask`` tool."""

from __future__ import annotations

import json
from typing import Any

import httpx

from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async


async def visible_pending(stack: TaiStack, port: int, token: str, *, timeout: float = 8.0) -> list[dict]:
    """Every item of the paged pending list ``token``'s caller reads."""
    url = f"{stack.origin(port)}/api/interactions"
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(url, params={"page": 1, "pageSize": 200}, headers=headers)
        resp.raise_for_status()
        return list(resp.json()["data"]["items"])


async def find_pending(stack: TaiStack, port: int, token: str, question: str, *, deadline: float = 8.0) -> dict:
    """The pending item carrying ``question`` in ``token``'s list, polled until it appears."""

    async def probe() -> dict | None:
        try:
            items = await visible_pending(stack, port, token, timeout=4.0)
        except httpx.HTTPError:
            return None
        for item in items:
            if question in json.dumps(item):
                return item
        return None

    found = await wait_for_async(probe, deadline=deadline, message=f"list item for {question!r} never appeared")
    assert found is not None
    return found


async def ask_as(
    stack: TaiStack, token: str, question: str, *, timeout: float | None = None, audience: str | None = None
) -> object:
    """Raise a blocking ``ask`` as ``token``'s caller and return its answer."""
    kwargs: dict[str, Any] = {"question": question}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if audience is not None:
        kwargs["audience"] = audience
    async with stack.mcp(port=stack.port_a, auth=token) as mcp:
        result = await mcp.call_tool("ask", kwargs)
    return result.data.answer


__all__ = ["ask_as", "find_pending", "visible_pending"]
