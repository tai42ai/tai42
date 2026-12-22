"""A route handler's request stand-in that answers a decoded JSON body as given."""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, cast

from starlette.datastructures import QueryParams
from starlette.requests import Request


def json_body_stand_in(
    body: Any = None, *, query_params: Mapping[str, Any] | None = None, **path_params: Any
) -> Request:
    """A request whose ``json()`` answers ``body`` as it is, or raises it when it is an exception, and whose
    ``body()`` answers ``body`` encoded, empty for ``None``.

    A ``None`` body decodes to ``None`` here, where a real request's empty body fails to decode.
    """

    async def _json() -> Any:
        if isinstance(body, BaseException):
            raise body
        return body

    async def _body() -> bytes:
        if isinstance(body, BaseException):
            raise body
        return b"" if body is None else json.dumps(body).encode()

    return cast(
        Request,
        SimpleNamespace(json=_json, body=_body, path_params=path_params, query_params=QueryParams(query_params or {})),
    )
