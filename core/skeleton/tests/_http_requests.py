"""Starlette requests a route handler reads, built without a server."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any, Literal

from starlette.requests import Request


def http_request(
    method: str = "GET",
    path: str = "/",
    *,
    body: bytes = b"",
    query: str = "",
    headers: Mapping[str, str] | None = None,
    path_params: Mapping[str, Any] | None = None,
    client: tuple[str, int] | None = None,
    after_body: Literal["body", "disconnect", "connected"] = "body",
) -> Request:
    """An HTTP request to ``path`` whose receive channel holds ``body`` in one message.

    ``after_body`` is what a read after that message yields: the message again (``"body"``), the
    client gone (``"disconnect"``), or nothing until cancelled, as a live client's connection
    does (``"connected"``).
    """
    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query.encode(),
        "headers": [(name.lower().encode(), value.encode()) for name, value in (headers or {}).items()],
        "path_params": dict(path_params or {}),
    }
    if client is not None:
        scope["client"] = client
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if delivered and after_body == "disconnect":
            return {"type": "http.disconnect"}
        if delivered and after_body == "connected":
            await asyncio.Event().wait()
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def path_params_request(**path_params: Any) -> Request:
    """A bodiless ``GET`` request carrying ``path_params``, for a handler that reads only those."""
    return http_request(path_params=path_params)


def raw_json_request(
    method: str,
    path: str,
    *,
    raw: bytes,
    query: str = "",
    after_body: Literal["body", "disconnect", "connected"] = "body",
    **path_params: Any,
) -> Request:
    """An ``http_request`` declaring a JSON body whose bytes are ``raw``, delivered as they are."""
    return http_request(
        method,
        path,
        body=raw,
        query=query,
        headers={"content-type": "application/json"},
        path_params=path_params,
        after_body=after_body,
    )


def json_request(
    method: str,
    path: str,
    *,
    body: Any = None,
    query: str = "",
    after_body: Literal["body", "disconnect", "connected"] = "body",
    **path_params: Any,
) -> Request:
    """An ``http_request`` declaring a JSON body: ``body`` encoded, or no body when it is ``None``."""
    raw = b"" if body is None else json.dumps(body).encode()
    return raw_json_request(method, path, raw=raw, query=query, after_body=after_body, **path_params)
