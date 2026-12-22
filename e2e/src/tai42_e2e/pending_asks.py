"""Reading and raising asks as a given caller: the paged pending list and an ask leaving it, the live stream and the
``ask`` tool.

The pending list is read as a ``token``'s caller, or through an :class:`ApiClient`. A ``token`` of ``None`` reads it
with no credential, as the stack's open caller.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from tai42_e2e.asks import ask_over
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

_PENDING_PAGE = "/api/interactions?page_size=200"


async def visible_pending(stack: TaiStack, port: int, token: str | None, *, timeout: float = 8.0) -> list[dict]:
    """Every item of the paged pending list ``token``'s caller reads."""
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(f"{stack.origin(port)}{_PENDING_PAGE}", headers=headers)
        resp.raise_for_status()
        return list(resp.json()["data"]["items"])


async def pending_items(api: ApiClient) -> list[dict]:
    """Every item of the paged pending list ``api``'s caller reads."""
    return list((await api.get(_PENDING_PAGE))["items"])


async def pending_ids(api: ApiClient) -> set[str]:
    """The id of every item of the paged pending list ``api``'s caller reads."""
    return {item["interaction_id"] for item in await pending_items(api)}


async def left_the_inbox(api: ApiClient, ask_id: str, *, deadline: float = SESSION_DEADLINE) -> None:
    """Wait up to ``deadline`` seconds for the ask ``ask_id`` to leave the pending list: the machinery closed it."""

    async def gone() -> bool:
        return ask_id not in await pending_ids(api)

    await wait_for_async(gone, deadline=deadline, message=f"ask {ask_id} never left the pending list")


async def find_pending(stack: TaiStack, port: int, token: str | None, question: str, *, deadline: float = 8.0) -> dict:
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


async def is_pending(stack: TaiStack, port: int, token: str | None, question: str) -> bool:
    """Whether an item carrying ``question`` is in ``token``'s list now (one read, no wait)."""
    return any(question in json.dumps(item) for item in await visible_pending(stack, port, token))


async def streamed_ask(
    stack: TaiStack, port: int, token: str | None, question: str, opened: asyncio.Event, *, deadline: float = 10.0
) -> dict:
    """The live stream's frame carrying ``question``, read as ``token``'s caller; ``opened`` is set once the stream
    answered, so an ask raised after it is a live frame."""
    url = f"{stack.origin(port)}/api/interactions/stream"
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}

    async def read() -> dict:
        async with httpx.AsyncClient(timeout=deadline) as client, client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            opened.set()
            async for line in resp.aiter_lines():
                if line.startswith("data:") and question in line:
                    return json.loads(line[len("data:") :].strip())
        raise AssertionError(f"the stream ended before a frame carrying {question!r}")

    return await asyncio.wait_for(read(), timeout=deadline)


async def ask_as(
    stack: TaiStack, token: str, question: str, *, timeout: float | None = None, audience: str | None = None
) -> object:
    """Raise a blocking ``ask`` as ``token``'s caller and return its answer."""
    kwargs: dict[str, Any] = {"question": question}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if audience is not None:
        kwargs["audience"] = audience
    return await ask_over(stack.mcp(port=stack.port_a, auth=token), kwargs)


__all__ = [
    "ask_as",
    "find_pending",
    "is_pending",
    "left_the_inbox",
    "pending_ids",
    "pending_items",
    "streamed_ask",
    "visible_pending",
]
