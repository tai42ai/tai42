"""What the doors of a record a web route sets whole do: read it, replace it and clear it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from tai42_channel_web.routes.envelope import _error, _invalid_body, _model_body, _ok
from tai42_channel_web.routes.managed_route import managed_route


async def read_record[RecordT: BaseModel](
    request: Request,
    get: Callable[[str], Awaitable[RecordT | None]],
    payload: Callable[[RecordT], dict[str, Any]],
    none_set: str,
) -> Response:
    """The record ``get`` finds, as ``payload`` answers it; 404 with ``none_set`` when there is none."""
    identity = managed_route(request)
    if isinstance(identity, JSONResponse):
        return identity
    record = await get(identity)
    if record is None:
        return _error(none_set, 404)
    return _ok(payload(record))


async def replace_record[RecordT: BaseModel](
    request: Request,
    model: type[RecordT],
    store: Callable[[str, RecordT], Awaitable[None]],
    payload: Callable[[RecordT], dict[str, Any]],
    check: Callable[[RecordT], object] | None = None,
) -> Response:
    """Store the body as the route's whole record and answer what is now stored.

    A body outside ``model``, or one ``check`` raises a ``ValueError`` for, answers 422 with the reason.
    """
    identity = managed_route(request)
    if isinstance(identity, JSONResponse):
        return identity
    record = await _model_body(request, model)
    if isinstance(record, JSONResponse):
        return record
    if check is not None:
        try:
            check(record)
        except ValueError as exc:
            return _error(_invalid_body(str(exc)), 422)
    await store(identity, record)
    return _ok(payload(record))


async def clear_record(request: Request, clear: Callable[[str], Awaitable[bool]], none_set: str) -> Response:
    """Delete the route's record; 404 with ``none_set`` when there is none."""
    identity = managed_route(request)
    if isinstance(identity, JSONResponse):
        return identity
    if not await clear(identity):
        return _error(none_set, 404)
    return _ok({"status": "cleared"})
