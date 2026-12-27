"""What a route handler's response carries."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from starlette.responses import Response

if TYPE_CHECKING:
    from starlette.types import Message


def response_json(response: Response) -> Any:
    """The JSON a route handler's response carries."""
    return json.loads(bytes(response.body))


def response_data(response: Response) -> Any:
    """The ``data`` of a route handler's JSON envelope."""
    return response_json(response)["data"]


def response_error(response: Response) -> Any:
    """The ``error`` of a route handler's JSON envelope."""
    return response_json(response)["error"]


async def sent_body(response: Response) -> bytes:
    """The body ``response`` sends, whole or in pieces."""
    sent: list[bytes] = []

    async def receive() -> Message:
        raise AssertionError("a response reads nothing from the client")

    async def send(message: Message) -> None:
        if message["type"] == "http.response.body":
            sent.append(message.get("body", b""))

    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    return b"".join(sent)
